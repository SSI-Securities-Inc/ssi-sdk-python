"""REST client for SSI API (async and sync)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
import ssl
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx

from ssi_sdk.config import Config
from ssi_sdk.constant import (
    AUTH_SCHEME_BEARER,
    CONTENT_TYPE_JSON,
    DEFAULT_MAX_GET_RETRIES,
    DEFAULT_USER_AGENT,
    HEADER_ACCEPT,
    HEADER_AUTHORIZATION,
    HEADER_CONTENT_TYPE,
    HEADER_RATE_LIMIT_LIMIT,
    HEADER_RATE_LIMIT_REMAINING,
    HEADER_RETRY_AFTER,
    HEADER_USER_AGENT,
    HTTP_STATUS_CONFLICT,
    RATE_LIMIT_DEFAULT_WAIT_MS,
    RATE_LIMIT_MAX_RETRIES,
    RATE_LIMIT_MAX_WAIT_MS,
    SMART_OTP_PENDING_CODE,
    SMART_OTP_PENDING_STATUS,
    SMART_OTP_TERMINAL_CODES,
    TRADING_API_PATH_PREFIXES,
)
from ssi_sdk.enums import HTTPStatus
from ssi_sdk.exceptions import (
    APIError,
    AuthenticationError,
    DuplicateRequestError,
    ForbiddenError,
    RateLimitError,
    SmartOTPPendingError,
    SmartOTPRejectedError,
    SSIError,
)
from ssi_sdk.transport.get_retry import RetryBudget, run_get_async, run_get_sync
from ssi_sdk.utils import http_log
from ssi_sdk.utils.redact import redact
from ssi_sdk.utils.retry import RateLimiter, retry_async, retry_sync

logger = logging.getLogger("ssi_sdk.transport.rest")

HEADER_ACCEPT_LANGUAGE = "Accept-Language"


def _json_or_none(response: httpx.Response) -> Any:
    """Parse the response body as JSON, or None when it is empty or not JSON."""
    try:
        return response.json()
    except ValueError:
        return None


def _int_or_none(value: Any) -> int | None:
    """Parse an int from a header/body value without raising."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _retry_after_ms(value: str | None) -> float | None:
    """Parse ``Retry-After`` (delta-seconds) into milliseconds; an HTTP-date or garbage is None."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds * 1000 if seconds >= 0 else None


def _server_code(body: Any) -> int | str | None:
    """Return the server's ``code`` from a ``{code, msg}`` body (int when numeric)."""
    if not isinstance(body, dict) or body.get("code") is None:
        return None
    code = body["code"]
    as_int = _int_or_none(code)
    return as_int if as_int is not None else str(code)


def _server_message(body: Any, text: str) -> str:
    """Return the server's ``msg``/``message``, else a short slice of the raw text."""
    if isinstance(body, dict):
        for key in ("msg", "message"):
            if body.get(key):
                return str(body[key])
    return text[:200]


def _error_for(response: httpx.Response, body: Any) -> SSIError:
    """Build the exception for a non-2xx response.

    The message carries only the server's code and msg, never the raw body or URL.
    """
    status = response.status_code
    code = _server_code(body)
    detail = _server_message(body, response.text)
    message = f"API error {status}" + (f" [{code}]" if code is not None else "")
    if detail:
        message = f"{message}: {detail}"
    kwargs: dict[str, Any] = {
        "status_code": status,
        "response_body": redact(body) if isinstance(body, dict) else None,
        "headers": dict(response.headers),
    }
    shown_code = code if code is not None else str(status)

    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return RateLimitError(
            message,
            retry_after_ms=_retry_after_ms(response.headers.get(HEADER_RETRY_AFTER)),
            code=shown_code,
            limit=_int_or_none(response.headers.get(HEADER_RATE_LIMIT_LIMIT)),
            remaining=_int_or_none(response.headers.get(HEADER_RATE_LIMIT_REMAINING)),
            **kwargs,
        )
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        if code in SMART_OTP_TERMINAL_CODES:
            return SmartOTPRejectedError(message, shown_code, **kwargs)
        if status == HTTPStatus.FORBIDDEN:
            return ForbiddenError(message, shown_code, **kwargs)
        return AuthenticationError(message, shown_code, **kwargs)
    if status == HTTP_STATUS_CONFLICT:
        return DuplicateRequestError(message, shown_code, **kwargs)
    return APIError(message, shown_code, **kwargs)


def _handle_response(response: httpx.Response) -> Any:
    """Parse and validate an HTTP response.

    Order matters: a pending Smart OTP arrives as HTTP 202 (not an error status), and a
    failure can arrive as HTTP 200 with a ``{code, msg}`` body.

    Returns:
        The parsed body. An empty result is ``{"code": 204, ...}`` (see ``is_no_content``).
    Raises:
        SmartOTPPendingError: HTTP 202 carrying code 401114.
        AuthenticationError (ForbiddenError for HTTP 403) / RateLimitError /
        DuplicateRequestError / APIError: non-2xx
            status, or a 2xx body whose ``code`` is neither 200 nor 204.
    """
    status = response.status_code
    if status >= HTTPStatus.BAD_REQUEST:
        raise _error_for(response, _json_or_none(response))

    if status == HTTPStatus.NO_CONTENT:
        return {}

    body = _json_or_none(response)
    if status == SMART_OTP_PENDING_STATUS and _server_code(body) == SMART_OTP_PENDING_CODE:
        raise SmartOTPPendingError(
            f"Smart OTP approval pending [{SMART_OTP_PENDING_CODE}]: {_server_message(body, '')}",
            SMART_OTP_PENDING_CODE,
            status_code=status,
            response_body=redact(body),
            headers=dict(response.headers),
        )
    if body is None:
        raise APIError(
            f"API returned a non-JSON body (HTTP {status})",
            code=str(status),
            status_code=status,
            headers=dict(response.headers),
        )
    if isinstance(body, dict) and ("msg" in body or "message" in body):
        code = _int_or_none(body.get("code"))
        if code is not None and code not in (HTTPStatus.OK, HTTPStatus.NO_CONTENT):
            raise _error_for(response, body)
    return body


def _route(config: Config, path: str) -> str:
    """The URL to request: ``path`` as is, or on the trading host for trading/account paths.

    Only when ``Config.trading_api_domain`` is set and differs from ``api_url``; the client's
    headers (bearer token) still apply, and the same rate limiter is shared.
    """
    if config.trading_api_domain and path.startswith(TRADING_API_PATH_PREFIXES):
        base = config.trading_api_url
        if base != config.api_url.rstrip("/"):
            return base + path
    return path


def _rate_wait(error: RateLimitError, attempt: int) -> float | None:
    """Seconds to wait after a 429 (``Retry-After``, else 1s doubling), or None to give up."""
    wait_ms = (
        error.retry_after_ms
        if error.retry_after_ms
        else RATE_LIMIT_DEFAULT_WAIT_MS * (2 ** min(max(attempt, 0), 30))
    )
    return wait_ms / 1000 if wait_ms <= RATE_LIMIT_MAX_WAIT_MS else None


def _observe_rate_limit(limiter: RateLimiter, response: httpx.Response) -> dict[str, int | None]:
    """Follow the server's quota headers: never exceed ``X-RateLimit-Limit`` per second, and rest
    for a second when ``X-RateLimit-Remaining`` hits 0. Returns the numbers seen."""
    seen = {
        "limit": _int_or_none(response.headers.get(HEADER_RATE_LIMIT_LIMIT)),
        "remaining": _int_or_none(response.headers.get(HEADER_RATE_LIMIT_REMAINING)),
    }
    if seen["limit"] is not None:
        limiter.cap(seen["limit"])
    if seen["remaining"] == 0:
        limiter.pause(1.0)
    return seen


def _should_retry(method: str, retry: bool | None) -> bool:
    """Whether a request may be replayed after a timeout (GET only unless forced)."""
    return method.upper() == "GET" if retry is None else retry


def _get_budget(config: Config, method: str, replayable: bool) -> RetryBudget | None:
    """The retry budget of a GET (decided by the real HTTP method), else None.

    None for every other verb: POST/PUT/DELETE/PATCH never get the 5xx/connection retry.
    """
    if not replayable or method.upper() != "GET":
        return None
    return RetryBudget(
        getattr(config, "max_get_retries", DEFAULT_MAX_GET_RETRIES), config.max_retries
    )


# -- file download (GET of a data link) ---------------------------------------------------
#
# The link of a file holds a one-time token in its query. Nothing built here may carry the link
# or the token: not a log line, not an error message, body, header or cause chain.

_DOWNLOAD_ERROR_BODY_LIMIT = 4096  # bytes of an error body read at most
# Every pattern below is a single character class under one ``*``/``+`` (no nested or overlapping
# repeat), so matching time is linear in the text length. A value runs to a safe delimiter
# (space, ``&``, ``;``, ``,``, ``)`` or the end), never to a quote: a quote can sit inside a token.
_TOKEN_IN_TEXT = re.compile(r"(?i)token=[^&;,)\s]*")
# ``Bearer`` may repeat ("Bearer Bearer abc"): the whole run of ``Bearer`` words is part of the
# match so the value after the last one is hidden too. One ``(?:bearer\s+)+`` then one value
# class: they cannot overlap (a value has no whitespace), so matching stays linear.
_BEARER_IN_TEXT = re.compile(r"(?i)\b(?:bearer\s+)+[^&;,)\s]+")
_LINK_IN_TEXT = re.compile(r"(?i)https?://\S*")
_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CODE_ALLOWED = re.compile(r"[0-9A-Za-z_-]{1,16}", re.ASCII)
_REDACTED = "[redacted]"
_TEXT_LIMIT = 200  # characters of a server message kept in an error
_SAFE_ERROR_HEADER = "retry-after"  # the only header an error of the download step keeps


def _safe_retry_after(value: object) -> bool:
    """A ``Retry-After`` worth copying into an error: ASCII digits only, at most 10 characters
    and no longer than the wait cap (anything else is dropped, the wait itself is unchanged)."""
    return (
        isinstance(value, str)
        and len(value) <= 10
        and re.fullmatch(r"[0-9]+", value) is not None
        and int(value) * 1000 <= RATE_LIMIT_MAX_WAIT_MS
    )


def _safe_error_headers(headers: Any) -> dict[str, str]:
    """The ``error.headers`` of a download answer: an allowlist of ``retry-after`` alone (every
    other header is dropped, a server can echo a token or link into any of them) and only when its
    value is plain. Anything unexpected (no headers, odd value, lookup failure) gives ``{}``."""
    try:
        value = headers.get(HEADER_RETRY_AFTER)
    except Exception:  # fail closed: no header is better than a doubtful one
        return {}
    if not _safe_retry_after(value):
        return {}
    return {_SAFE_ERROR_HEADER: value.strip()}


def _clean_text(text: str, limit: int = _TEXT_LIMIT) -> str:
    """A server message made safe for an error or a log: no ``token=...``, no ``Bearer ...``, no
    ``http(s)://...`` link, no control character (CR, LF, ESC...), cut to ``limit`` characters."""
    text = _TOKEN_IN_TEXT.sub(_REDACTED, text)
    text = _BEARER_IN_TEXT.sub(f"Bearer {_REDACTED}", text)
    text = _LINK_IN_TEXT.sub(_REDACTED, text)
    return _CONTROL_CHARS.sub(" ", text)[:limit]


def _allowed_code(code: object) -> int | str | None:
    """The server's ``code`` when it is short and plain (letters, digits, ``_``, ``-``; at most 16
    characters), else None. A code is shown in messages and logs, so anything else is dropped."""
    if code is None:
        return None
    return code if _CODE_ALLOWED.fullmatch(str(code)) else None


_LISTING_UNREADABLE = "The file listing could not be read"


# How ``_error_for`` and the pending-Smart-OTP error start their message: ``<start> ...: <msg>``.
_SERVER_MESSAGE_STARTS = ("API error ", "Smart OTP approval pending ")


def _listing_msg(message: object, body_msg: object) -> str:
    """The server's own text of a listing error, cleaned.

    An error built by ``_error_for`` has the message ``API error <status> [<code>]: <msg>`` and a
    ``response_body`` that already went through ``redact``, whose Bearer rule can leave the last
    value of a repeated ``Bearer`` readable. For such an error ``msg`` is read from the message
    (still the server's text), not from the body, and goes through ``_clean_text``; a message
    without ``": "`` gives an empty text. Any other error has no such message: ``body_msg`` is used.
    """
    text = str(message)
    if text.startswith(_SERVER_MESSAGE_STARTS):
        _, found, tail = text.partition(": ")
        return _clean_text(tail) if found else ""
    return _clean_text(str(body_msg))


def _safe_listing_error(exc: BaseException) -> BaseException:
    """``exc`` (an error of the ``GET data/file`` step) with nothing a server could echo back.

    The answer to a listing can name a file link and its token in the body or in any header, so the
    error keeps only what the download step keeps: ``status_code``, a plain ``code``, a ``msg``
    that went through ``_clean_text``, and a plain ``retry-after``. The cause chain is cut. A body
    too deep to read (``RecursionError``) becomes one fixed ``APIError``. Fail closed: if the
    cleaning itself fails, the fixed ``APIError`` is returned.
    """
    if isinstance(exc, RecursionError):
        return APIError(_LISTING_UNREADABLE)
    if not isinstance(exc, SSIError):
        return exc
    try:
        status = exc.status_code if isinstance(exc.status_code, int) else None
        code = _allowed_code(exc.code)
        if code is None and status is not None:
            code = str(status)
        body = exc.response_body
        shown: dict[str, Any] | None = None
        if isinstance(body, dict):
            msg = body.get("msg") or body.get("message") or ""
            shown = {
                "code": _allowed_code(body.get("code")),
                "msg": _listing_msg(exc.message, msg) if msg else "",
            }
        exc.message = _clean_text(str(exc.message), 2 * _TEXT_LIMIT)
        exc.args = (exc.message,)
        exc.code = code
        exc.response_body = shown
        exc.headers = _safe_error_headers(httpx.Headers(exc.headers))
        exc.__cause__ = None
        exc.__context__ = None
    except (Exception, RecursionError):
        return APIError(_LISTING_UNREADABLE, status_code=getattr(exc, "status_code", None))
    return exc


class DownloadTransportError(APIError):
    """A file download failed on the connection (connect, timeout or a body that broke off).

    The message is generic and the original library error is dropped (it can hold the URL).
    """


# Headers of an answer that must never reach a log (httpcore prints them at DEBUG):
# Content-Disposition (a server-chosen file name), Location (a redirect target that can hold a
# token), cookies and credentials.
#
# The scan is linear: a regex finds only the opening ``(b'name', b'`` (no repeat that can match the
# same text two ways), then one pass over the value ends at its first unescaped closing quote.
# A value that never closes is cut off at the end of the text: the rest is dropped, not shown.
_SENSITIVE_HEADER_OPEN = re.compile(r"\(b?(['\"])([^'\"]{1,64})\1,\s*b?(['\"])")
# A header is hidden when its name holds one of these (a deny list by name part: a signature, a
# token, a key, a session or cookie, a redirect target, a file name, a credential).
_SENSITIVE_HEADER_PARTS = (
    "authoriz",
    "cookie",
    "credential",
    "disposition",
    "key",
    "link",
    "location",
    "otp",
    "password",
    "pin",
    "referer",
    "secret",
    "session",
    "signature",
    "token",
)


def _is_sensitive_header(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in _SENSITIVE_HEADER_PARTS)
_QUOTED_TAIL = {
    quote: re.compile(rf"[^{quote}\\]*(?:\\.[^{quote}\\]*)*{quote}", re.DOTALL)
    for quote in ("'", '"')
}
_HEADER_REDACTED = f"(b'{_REDACTED}', b'{_REDACTED}')"  # name and value both: no trace
# ``httpx`` logs through the logger of that name; ``httpcore`` logs through the children below (the
# parent ``httpcore`` emits no record itself, so a filter there would do nothing).
_HTTP_LIBRARY_LOGGERS = (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)


def _mask_log_text(text: str) -> str:
    """``text`` without any ``token=...``, without the name or value of a sensitive header and
    without the account or identity values of a URL query."""
    parts: list[str] = []
    pos = 0
    scan = 0
    while True:
        opened = _SENSITIVE_HEADER_OPEN.search(text, scan)
        if opened is None:
            break
        if not _is_sensitive_header(opened.group(2)):
            scan = opened.end()
            continue
        parts.append(text[pos : opened.start()])
        parts.append(_HEADER_REDACTED)
        closed = _QUOTED_TAIL[opened.group(3)].match(text, opened.end())
        if closed is None:  # never closed: nothing after this point is trusted
            pos = len(text)
            break
        pos = closed.end()
        if text.startswith(")", pos):
            pos += 1
        scan = pos
    parts.append(text[pos:])
    masked = _TOKEN_IN_TEXT.sub(_REDACTED, "".join(parts))
    return http_log.mask_identifiers_in_url_text(masked)


class _TokenLogFilter(logging.Filter):
    """Mask the secrets in records of the HTTP libraries: ``httpx`` logs each request URL at INFO
    (a file link carries its token in the query) and ``httpcore`` logs the response headers at
    DEBUG. A filter on a logger sees only the records that logger emits itself, so it is added to
    each of them (``httpcore`` writes through its child loggers)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
            masked = _mask_log_text(_CONTROL_CHARS.sub(" ", text))
        except Exception:  # unreadable record: drop it rather than risk a leak
            return False
        if masked != text:
            record.msg = masked
            record.args = ()
        return True


def _mask_http_library_logs() -> None:
    """Attach the mask to every logger of httpx/httpcore (idempotent). It only rewrites records;
    it never changes a level, a handler or ``propagate``, so the user's logging setup stays."""
    names = set(_HTTP_LIBRARY_LOGGERS)
    names.update(n for n in list(logging.root.manager.loggerDict) if n.startswith("httpcore."))
    for name in names:
        lib_logger = logging.getLogger(name)
        if not any(isinstance(f, _TokenLogFilter) for f in lib_logger.filters):
            lib_logger.addFilter(_TokenLogFilter())


_mask_http_library_logs()


def _transport_error(timed_out: bool) -> DownloadTransportError:
    if timed_out:
        return DownloadTransportError("File download timed out", code="DOWNLOAD_TIMEOUT")
    return DownloadTransportError("File download failed (connection error)", code="DOWNLOAD_FAILED")


def _is_tls_error(exc: BaseException) -> bool:
    """True when a TLS failure (certificate, handshake) is in the cause chain of ``exc``."""
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen and len(seen) < 10:
        if isinstance(node, ssl.SSLError):
            return True
        seen.add(id(node))
        node = node.__cause__ or node.__context__
    return False


def _send_failure(exc: BaseException) -> APIError:
    """The error for a request that did not get an answer. A TLS failure is final (a plain
    ``APIError``, never retried: a retry cannot fix a certificate); other connection failures are
    ``DownloadTransportError`` (retryable). No cause is kept (it can hold the URL)."""
    if _is_tls_error(exc):
        return APIError("File download failed (TLS error)", code="DOWNLOAD_TLS")
    return _transport_error(isinstance(exc, httpx.TimeoutException))


def _unreadable_download_error(status: int, headers: Any) -> APIError:
    """The one fixed error for an answer whose body cannot be read (nested too deep)."""
    return APIError(
        "File download failed (unreadable error response)",
        code=str(status),
        status_code=status,
        headers=_safe_error_headers(headers),
    )


def _download_error_for(status: int, raw_body: bytes | None, headers: Any) -> SSIError:
    """The exception for a non-200 answer of a file download.

    Only status, code and msg of the server's body are used; ``error.headers`` keeps only a plain
    ``retry-after``. Redirects (3xx) are never followed, so any 3xx is an error and ``Location`` is dropped.
    """
    if 300 <= status < 400:
        return APIError(
            "File download was redirected; redirects are not followed",
            code=str(status),
            status_code=status,
        )
    body: Any = None
    if raw_body:
        try:
            body = json.loads(raw_body)
        except ValueError:
            body = None
        except RecursionError:  # a body nested too deep to read: say so, show nothing of it
            return _unreadable_download_error(status, headers)
    try:
        code = _allowed_code(_server_code(body))
        detail = _clean_text(_server_message(body, ""))
    except RecursionError:  # a msg or code nested too deep to turn into text
        return _unreadable_download_error(status, headers)
    message = f"API error {status}" + (f" [{code}]" if code is not None else "")
    if detail:
        message = f"{message}: {detail}"
    shown_code = code if code is not None else str(status)
    kwargs: dict[str, Any] = {
        "status_code": status,
        "response_body": {"code": code, "msg": detail} if code is not None or detail else None,
        "headers": _safe_error_headers(headers),
    }
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return RateLimitError(
            message,
            retry_after_ms=_retry_after_ms(headers.get(HEADER_RETRY_AFTER)),
            code=shown_code,
            limit=_int_or_none(headers.get(HEADER_RATE_LIMIT_LIMIT)),
            remaining=_int_or_none(headers.get(HEADER_RATE_LIMIT_REMAINING)),
            **kwargs,
        )
    if status == HTTPStatus.FORBIDDEN:
        return ForbiddenError(message, shown_code, **kwargs)
    if status == HTTPStatus.UNAUTHORIZED:
        return AuthenticationError(message, shown_code, **kwargs)
    if status != HTTPStatus.OK:
        return APIError(message, shown_code, **kwargs)
    return APIError("Unexpected answer to a file download", code=str(status), status_code=status)


def _plain_download_request(client: Any, url: str) -> Any:
    """A GET for ``url`` carrying the client's bearer token but no cookie."""
    request = client.build_request("GET", url, headers={HEADER_ACCEPT: "*/*"})
    request.headers.pop("Cookie", None)
    return request


def _read_error_body_sync(response: httpx.Response) -> bytes | None:
    """At most a few KB of an error body; None when it cannot be read."""
    data = b""
    failed = False
    try:
        with contextlib.closing(response.iter_bytes()) as chunks:
            for chunk in chunks:
                data += chunk
                if len(data) >= _DOWNLOAD_ERROR_BODY_LIMIT:
                    break
    except Exception:
        failed = True
    return None if failed else data[:_DOWNLOAD_ERROR_BODY_LIMIT]


async def _read_error_body_async(response: httpx.Response) -> bytes | None:
    """At most a few KB of an error body; None when it cannot be read."""
    data = b""
    failed = False
    try:
        async with contextlib.aclosing(response.aiter_bytes()) as chunks:
            async for chunk in chunks:
                data += chunk
                if len(data) >= _DOWNLOAD_ERROR_BODY_LIMIT:
                    break
    except Exception:
        failed = True
    return None if failed else data[:_DOWNLOAD_ERROR_BODY_LIMIT]


DOWNLOAD_DEADLINE_MESSAGE = "The file took longer than the allowed time; cancelled"


def _deadline_error() -> APIError:
    return APIError(DOWNLOAD_DEADLINE_MESSAGE)


class _ReadCap:
    """Keeps one read of the body from waiting longer than the time left of the file's deadline.

    ``deadline_left`` returns the seconds left (None: no deadline). Before each read the read
    timeout of the request is lowered to that time; the timeout dict is the one the HTTP library
    looks at on every read. If it cannot be reached, the deadline is still checked between reads.
    """

    def __init__(self, response: httpx.Response, deadline_left: Callable[[], float] | None) -> None:
        self._left = deadline_left
        self._timeouts: dict[str, Any] | None = None
        self._base: float | None = None
        self.capped = False
        if deadline_left is None:
            return
        try:
            timeouts = response.request.extensions.get("timeout")
        except Exception:
            timeouts = None
        if isinstance(timeouts, dict):
            self._timeouts = timeouts
            self._base = timeouts.get("read")

    def arm(self) -> None:
        """Raise when the deadline has passed; else cap the read timeout to what is left."""
        if self._left is None:
            return
        left = self._left()
        if left <= 0:
            raise _deadline_error()
        if self._timeouts is not None:
            self.capped = self._base is None or left < self._base
            if self.capped:
                self._timeouts["read"] = left

    def failure(self, timed_out: bool) -> APIError:
        """The error for a read that failed: the deadline if it was the one that cut the read."""
        return _deadline_error() if timed_out and self.capped else _transport_error(timed_out)


def _slices(piece: bytes, chunk_size: int) -> Iterator[bytes]:
    """``piece`` cut into parts of at most ``chunk_size`` bytes (a decoded piece can be larger)."""
    if len(piece) <= chunk_size:
        yield piece
        return
    for start in range(0, len(piece), chunk_size):
        yield piece[start : start + chunk_size]


def _iter_body_sync(
    response: httpx.Response,
    chunk_size: int,
    deadline_left: Callable[[], float] | None = None,
) -> Iterator[bytes]:
    """The body in pieces of at most ``chunk_size`` bytes, each handed on as soon as it arrives
    (a slow trickle must reach the caller's deadline check, so nothing is held back to fill a
    chunk). A failure on the way becomes ``DownloadTransportError`` (no cause)."""
    chunks = response.iter_bytes()
    cap = _ReadCap(response, deadline_left)
    try:
        while True:
            cap.arm()
            failure: APIError | None = None
            try:
                piece = next(chunks)
            except StopIteration:
                return
            except Exception as exc:
                failure = cap.failure(isinstance(exc, httpx.TimeoutException))
            if failure is not None:
                raise failure
            yield from _slices(piece, chunk_size)
    finally:
        chunks.close()


async def _iter_body_async(
    response: httpx.Response,
    chunk_size: int,
    deadline_left: Callable[[], float] | None = None,
) -> AsyncIterator[bytes]:
    """The body in pieces of at most ``chunk_size`` bytes, each handed on as soon as it arrives;
    a failure on the way becomes ``DownloadTransportError`` (no cause)."""
    chunks = response.aiter_bytes()
    cap = _ReadCap(response, deadline_left)
    try:
        while True:
            cap.arm()
            failure: APIError | None = None
            try:
                piece = await chunks.__anext__()
            except StopAsyncIteration:
                return
            except Exception as exc:
                failure = cap.failure(isinstance(exc, httpx.TimeoutException))
            if failure is not None:
                raise failure
            for part in _slices(piece, chunk_size):
                yield part
    finally:
        await chunks.aclose()


class AsyncRestClient:
    """Async HTTP client for SSI REST API."""

    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None):
        """Initialize the async REST client with the given configuration.

        Args:
            config: SDK configuration.
            transport: Optional httpx transport (used by tests to inject a mock).
        """
        self._config = config
        self._transport = transport
        self._rate_limiter = RateLimiter(config.rate_limit_per_second)
        self.rate_limit: dict[str, int | None] = {}  # last X-RateLimit-Limit / -Remaining seen
        self._client: httpx.AsyncClient | None = None
        # Hosts besides ``api_url`` that a file link may point at (an IP only when listed).
        self.download_hosts: tuple[str, ...] = tuple(getattr(config, "download_hosts", None) or ())
        # Internal test hooks: how a GET retry waits, its jitter and the clock for Retry-After.
        self._async_sleep = asyncio.sleep
        self._jitter = random.random
        self._now = None
        self._headers: dict = {
            HEADER_CONTENT_TYPE: CONTENT_TYPE_JSON,
            HEADER_ACCEPT: CONTENT_TYPE_JSON,
            HEADER_USER_AGENT: config.user_agent or DEFAULT_USER_AGENT,
        }
        language = getattr(config, "accept_language", None)
        if language:  # opt-in; Config already validated it as one language tag
            self._headers[HEADER_ACCEPT_LANGUAGE] = language

    async def _get_client(self) -> httpx.AsyncClient:
        """Return the cached HTTP client, lazily creating it if needed."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self._config.api_url,
                timeout=self._config.timeout_ms / 1000,
                headers=self._headers,
                proxy=self._config.proxy,
                transport=self._transport,
            )
        return self._client

    @property
    def config(self) -> Config:
        """The SDK configuration this client was built with."""
        return self._config

    def clear_auth_header(self) -> None:
        """Drop the bearer token so a dead token is no longer sent."""
        self._headers.pop(HEADER_AUTHORIZATION, None)
        if self._client is not None and not self._client.is_closed:
            self._client.headers.pop(HEADER_AUTHORIZATION, None)

    def get_private_key(self) -> str:
        """Get the private key used for signing requests.

        Returns:
            The configured private key string.
        """
        return self._config.private_key

    def set_auth_header(self, token: str) -> None:
        """Update the authorization header with a bearer token.

        Args:
            token: The bearer token to set on outgoing requests.
        """
        self._headers[HEADER_AUTHORIZATION] = f"{AUTH_SCHEME_BEARER}{token}"
        # Update the live client's headers in place — recreating it would leak
        # the open connection pool.
        if self._client is not None and not self._client.is_closed:
            self._client.headers[HEADER_AUTHORIZATION] = self._headers[HEADER_AUTHORIZATION]

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        content: str | None = None,
        headers: dict[str, str] | None = None,
        retry: bool | None = None,
    ) -> dict[str, Any]:
        """Make an authenticated async HTTP request.

        Args:
            method: The HTTP verb to use (e.g. ``GET``, ``POST``).
            path: The endpoint path appended to the base API URL.
            params: Optional query parameters.
            json_body: Optional JSON payload to send as the request body.
            data: Optional form-encoded data to send as the request body.
            content: Optional raw request body (e.g. signed orders).
            headers: Optional extra headers merged into the request.
            retry: Retry transient failures. Defaults to True for GET and False for every other
                verb: a timed-out POST/PUT/DELETE may already have been processed (an order, an
                OTP), so replaying it is not safe. A GET is retried up to
                ``Config.max_get_retries`` times (default 3) on HTTP 502/503/504, connection
                errors and timeouts; ``retry=False`` turns that off for the call. Forcing
                ``retry=True`` on another verb replays timeouts only, as before.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        url = _route(self._config, path)
        replayable = _should_retry(method, retry)
        budget = _get_budget(self._config, method, replayable)
        trace = http_log.start(logger, method, path)

        async def _do_request() -> dict[str, Any]:
            client = await self._get_client()
            if trace is not None:
                trace.sending(
                    client,
                    method,
                    url,
                    params=params,
                    json=json_body,
                    data=data,
                    content=content,
                    headers=headers,
                )
            try:
                response = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    data=data,
                    content=content,
                    headers=headers,
                )
            except BaseException as exc:
                if trace is not None:
                    trace.failed(exc)
                raise
            if trace is not None:
                trace.received(response)
            self.rate_limit = _observe_rate_limit(self._rate_limiter, response)
            return _handle_response(response)

        attempt = 0
        while True:
            await self._rate_limiter.async_acquire()
            try:
                if not replayable:
                    return await _do_request()
                if budget is None:  # a verb other than GET, retry forced: timeouts only
                    return await retry_async(
                        _do_request,
                        max_retries=self._config.max_retries,
                        delay_ms=self._config.retry_delay_ms,
                    )
                return await run_get_async(
                    _do_request,
                    budget,
                    retry_delay_ms=self._config.retry_delay_ms,
                    sleep=self._async_sleep,
                    jitter=self._jitter,
                    acquire=self._rate_limiter.async_acquire,
                    now=self._now,
                )
            except RateLimitError as exc:
                wait = _rate_wait(exc, attempt)
                if not replayable or wait is None or attempt >= RATE_LIMIT_MAX_RETRIES:
                    raise
                logger.info("429 on %s: waiting %.1fs (attempt %d)", path, wait, attempt + 1)
                self._rate_limiter.pause(wait)
                attempt += 1

    @contextlib.asynccontextmanager
    async def stream_file(
        self,
        url: str,
        *,
        chunk_size: int = 1024 * 1024,
        deadline_left: Callable[[], float] | None = None,
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        """GET a file link as a stream; yields an async iterator over the body in chunks.

        The caller must have checked ``url`` (host, path, token query) first: this sends the
        bearer token to whatever it is given. Redirects are not followed and no cookie is sent.
        A 4xx/5xx answer raises the matching SDK error (status, code and msg only) before
        anything is yielded; a connection failure or a body that breaks off raises
        ``DownloadTransportError`` with a generic message and no cause. There is no retry here:
        the token is single-use, so the caller decides. ``deadline_left`` (seconds left of the
        caller's deadline for this file) caps each read of the body; when it runs out the call
        raises a plain ``APIError`` (not retryable).
        """
        _mask_http_library_logs()
        trace = http_log.start_download(logger, url)
        client = await self._get_client()
        failure: APIError | None = None
        response = None
        if trace is not None:
            trace.sending_download()
        try:
            response = await client.send(
                _plain_download_request(client, url), stream=True, follow_redirects=False
            )
        except Exception as exc:  # whatever the HTTP layer raises can carry the URL
            if trace is not None:
                trace.failed(exc)
            failure = _send_failure(exc)
        if failure is not None:  # raised outside the except block: no __context__
            raise failure
        try:
            if response.status_code != HTTPStatus.OK:
                raw = await _read_error_body_async(response)
                if trace is not None:
                    trace.plain_answer(response.status_code, len(raw or b""))
                raise _download_error_for(response.status_code, raw, response.headers)
            body = _iter_body_async(response, chunk_size, deadline_left)
            shown = body
            if trace is not None:
                trace.status = response.status_code
                shown = trace.ameter(body)
            try:
                yield shown
            except BaseException as exc:
                if trace is not None:
                    trace.note_error(exc)
                raise
            finally:
                await body.aclose()
                if trace is not None:
                    trace.finish_stream()
        finally:
            await response.aclose()

    async def get(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a GET request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a POST request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return await self.request("POST", path, **kwargs)

    async def put(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a PUT request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return await self.request("PUT", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a DELETE request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return await self.request("DELETE", path, **kwargs)

    async def close(self) -> None:
        """Close the underlying HTTP client and release its connections."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None


class RestClient:
    """Synchronous HTTP client for SSI REST API."""

    def __init__(self, config: Config, transport: httpx.BaseTransport | None = None):
        """Initialize the sync REST client with the given configuration.

        Args:
            config: SDK configuration.
            transport: Optional httpx transport (used by tests to inject a mock).
        """
        self._config = config
        self._transport = transport
        self._rate_limiter = RateLimiter(config.rate_limit_per_second)
        self.rate_limit: dict[str, int | None] = {}  # last X-RateLimit-Limit / -Remaining seen
        self._client: httpx.Client | None = None
        # Hosts besides ``api_url`` that a file link may point at (an IP only when listed).
        self.download_hosts: tuple[str, ...] = tuple(getattr(config, "download_hosts", None) or ())
        # Internal test hooks: how a GET retry waits, its jitter and the clock for Retry-After.
        self._sleep = time.sleep
        self._jitter = random.random
        self._now = None
        self._headers: dict = {
            HEADER_CONTENT_TYPE: CONTENT_TYPE_JSON,
            HEADER_ACCEPT: CONTENT_TYPE_JSON,
            HEADER_USER_AGENT: config.user_agent or DEFAULT_USER_AGENT,
        }
        language = getattr(config, "accept_language", None)
        if language:  # opt-in; Config already validated it as one language tag
            self._headers[HEADER_ACCEPT_LANGUAGE] = language

    def _get_client(self) -> httpx.Client:
        """Return the cached HTTP client, lazily creating it if needed."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.Client(
                base_url=self._config.api_url,
                timeout=self._config.timeout_ms / 1000,
                headers=self._headers,
                proxy=self._config.proxy,
                transport=self._transport,
            )
        return self._client

    @property
    def config(self) -> Config:
        """The SDK configuration this client was built with."""
        return self._config

    def clear_auth_header(self) -> None:
        """Drop the bearer token so a dead token is no longer sent."""
        self._headers.pop(HEADER_AUTHORIZATION, None)
        if self._client is not None and not self._client.is_closed:
            self._client.headers.pop(HEADER_AUTHORIZATION, None)

    def get_private_key(self) -> str:
        """Get the private key used for signing requests.

        Returns:
            The configured private key string.
        """
        return self._config.private_key

    def set_auth_header(self, token: str) -> None:
        """Update the authorization header with a bearer token.

        Args:
            token: The bearer token to set on outgoing requests.
        """
        self._headers[HEADER_AUTHORIZATION] = f"{AUTH_SCHEME_BEARER}{token}"
        # Update the live client's headers in place — recreating it would leak
        # the open connection pool.
        if self._client is not None and not self._client.is_closed:
            self._client.headers[HEADER_AUTHORIZATION] = self._headers[HEADER_AUTHORIZATION]

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        content: str | None = None,
        headers: dict[str, str] | None = None,
        retry: bool | None = None,
    ) -> dict[str, Any]:
        """Make an authenticated synchronous HTTP request.

        Args:
            method: The HTTP verb to use (e.g. ``GET``, ``POST``).
            path: The endpoint path appended to the base API URL.
            params: Optional query parameters.
            json_body: Optional JSON payload to send as the request body.
            data: Optional form-encoded data to send as the request body.
            content: Optional raw request body (e.g. signed orders).
            headers: Optional extra headers merged into the request.
            retry: Retry transient failures. Defaults to True for GET and False for every other
                verb: a timed-out POST/PUT/DELETE may already have been processed (an order, an
                OTP), so replaying it is not safe. A GET is retried up to
                ``Config.max_get_retries`` times (default 3) on HTTP 502/503/504, connection
                errors and timeouts; ``retry=False`` turns that off for the call. Forcing
                ``retry=True`` on another verb replays timeouts only, as before.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        url = _route(self._config, path)
        replayable = _should_retry(method, retry)
        budget = _get_budget(self._config, method, replayable)
        trace = http_log.start(logger, method, path)

        def _do_request() -> dict[str, Any]:
            client = self._get_client()
            if trace is not None:
                trace.sending(
                    client,
                    method,
                    url,
                    params=params,
                    json=json_body,
                    data=data,
                    content=content,
                    headers=headers,
                )
            try:
                response = client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    data=data,
                    content=content,
                    headers=headers,
                )
            except BaseException as exc:
                if trace is not None:
                    trace.failed(exc)
                raise
            if trace is not None:
                trace.received(response)
            self.rate_limit = _observe_rate_limit(self._rate_limiter, response)
            return _handle_response(response)

        attempt = 0
        while True:
            self._rate_limiter.acquire()
            try:
                if not replayable:
                    return _do_request()
                if budget is None:  # a verb other than GET, retry forced: timeouts only
                    return retry_sync(
                        _do_request,
                        max_retries=self._config.max_retries,
                        delay_ms=self._config.retry_delay_ms,
                    )
                return run_get_sync(
                    _do_request,
                    budget,
                    retry_delay_ms=self._config.retry_delay_ms,
                    sleep=self._sleep,
                    jitter=self._jitter,
                    acquire=self._rate_limiter.acquire,
                    now=self._now,
                )
            except RateLimitError as exc:
                wait = _rate_wait(exc, attempt)
                if not replayable or wait is None or attempt >= RATE_LIMIT_MAX_RETRIES:
                    raise
                logger.info("429 on %s: waiting %.1fs (attempt %d)", path, wait, attempt + 1)
                self._rate_limiter.pause(wait)
                attempt += 1

    @contextlib.contextmanager
    def stream_file(
        self,
        url: str,
        *,
        chunk_size: int = 1024 * 1024,
        deadline_left: Callable[[], float] | None = None,
    ) -> Iterator[Iterator[bytes]]:
        """GET a file link as a stream; yields an iterator over the body in chunks.

        The caller must have checked ``url`` (host, path, token query) first: this sends the
        bearer token to whatever it is given. Redirects are not followed and no cookie is sent.
        A 4xx/5xx answer raises the matching SDK error (status, code and msg only) before
        anything is yielded; a connection failure or a body that breaks off raises
        ``DownloadTransportError`` with a generic message and no cause. There is no retry here:
        the token is single-use, so the caller decides. ``deadline_left`` (seconds left of the
        caller's deadline for this file) caps each read of the body; when it runs out the call
        raises a plain ``APIError`` (not retryable).
        """
        _mask_http_library_logs()
        trace = http_log.start_download(logger, url)
        client = self._get_client()
        failure: APIError | None = None
        response = None
        if trace is not None:
            trace.sending_download()
        try:
            response = client.send(
                _plain_download_request(client, url), stream=True, follow_redirects=False
            )
        except Exception as exc:  # whatever the HTTP layer raises can carry the URL
            if trace is not None:
                trace.failed(exc)
            failure = _send_failure(exc)
        if failure is not None:  # raised outside the except block: no __context__
            raise failure
        try:
            if response.status_code != HTTPStatus.OK:
                raw = _read_error_body_sync(response)
                if trace is not None:
                    trace.plain_answer(response.status_code, len(raw or b""))
                raise _download_error_for(response.status_code, raw, response.headers)
            body = _iter_body_sync(response, chunk_size, deadline_left)
            shown = body
            if trace is not None:
                trace.status = response.status_code
                shown = trace.meter(body)
            try:
                yield shown
            except BaseException as exc:
                if trace is not None:
                    trace.note_error(exc)
                raise
            finally:
                body.close()
                if trace is not None:
                    trace.finish_stream()
        finally:
            response.close()

    def get(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a GET request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a POST request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a PUT request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Send a DELETE request.

        Args:
            path: The endpoint path appended to the base API URL.
            **kwargs: Additional arguments forwarded to ``request``.
        Returns:
            The parsed JSON response body as a dict.
        Raises:
            AuthenticationError: If the response status is 401 or 403.
            RateLimitError: If the response status is 429.
            APIError: If the response status is any other 4xx/5xx error.
        """
        return self.request("DELETE", path, **kwargs)

    def close(self) -> None:
        """Close the underlying HTTP client and release its connections."""
        if self._client is not None and not self._client.is_closed:
            self._client.close()
            self._client = None
