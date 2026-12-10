"""Automatic retry of REST GET requests on transient failures (internal, not public API).

Only a GET is ever replayed here (the caller decides from the real HTTP method): a POST/PUT/
DELETE may already have been processed (an order, an OTP, a transfer), so it never reaches this
module. A GET is retried on HTTP 502/503/504, on network-level connection errors and on timeouts,
all drawing on one budget (``Config.max_get_retries``). Never retried: 4xx, 500, 429 (the client
has its own wait for it), TLS/certificate errors, unknown errors and a cancelled call.
"""

from __future__ import annotations

import logging
import re
import socket
import ssl
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import httpx

from ssi_sdk.constant import DEFAULT_RETRY_DELAY_MS, HEADER_RETRY_AFTER, MAX_GET_RETRIES_LIMIT
from ssi_sdk.exceptions import APIError

logger = logging.getLogger("ssi_sdk.transport.rest")

RETRY_STATUSES = frozenset({502, 503, 504})
BACKOFF_BASE_S = 0.5  # first retry waits 0.5 s, then doubles
MAX_WAIT_S = 5.0  # cap of one backoff wait
MAX_TOTAL_WAIT_S = 15.0  # cap of all waits of one request
RETRY_AFTER_CAP_S = 10.0  # a valid Retry-After is honoured up to this
RETRY_AFTER_IGNORE_ABOVE_S = 86_400  # longer than a day is not credible: ignored
JITTER_FRACTION = 0.25  # backoff grows by 0..25% so many clients do not retry in step
MAX_EXPONENT = 10  # clamp before 2 ** n so a huge attempt number can never overflow

KIND_STATUS = "status"
KIND_CONNECTION = "connection"
KIND_TIMEOUT = "timeout"

_MONTHS = {
    m: i
    for i, m in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1
    )
}
# IMF-fixdate only ("Sun, 06 Nov 1994 08:49:37 GMT"). Looser parsers (email.utils) accept times
# without a date, ISO-8601 and "12/7/2026 12:00:05", so the shape is checked here by hand.
_HTTP_DATE_RE = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (\d{2}) (" + "|".join(_MONTHS) + r") (\d{4}) "
    r"(\d{2}):(\d{2}):(\d{2}) GMT",
    re.ASCII,
)
_SECONDS_RE = re.compile(r"[0-9]{1,10}", re.ASCII)
_MAX_RETRY_AFTER_LEN = 64


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_retry_after(value: object, now: datetime | None = None) -> float | None:
    """``Retry-After`` as seconds to wait (at most 10), or None when it must be ignored.

    Accepted: whole seconds, or an IMF-fixdate HTTP-date. Ignored (None): anything else, 0,
    a date in the past or now, and anything longer than one day. A usable value is clamped.
    """
    if not isinstance(value, str):
        return None
    text = value.strip(" \t")
    if not text or len(text) > _MAX_RETRY_AFTER_LEN:
        return None
    if _SECONDS_RE.fullmatch(text):
        seconds = float(int(text))
    else:
        match = _HTTP_DATE_RE.fullmatch(text)
        if match is None:
            return None
        day, month, year, hour, minute, second = match.groups()
        try:
            when = datetime(
                int(year), _MONTHS[month], int(day), int(hour), int(minute), int(second),
                tzinfo=timezone.utc,
            )  # fmt: skip
        except ValueError:
            return None
        seconds = (when - (now or _now())).total_seconds()
    if seconds <= 0 or seconds > RETRY_AFTER_IGNORE_ABOVE_S:
        return None
    return min(seconds, RETRY_AFTER_CAP_S)


def _unit(value: object) -> float:
    """A jitter sample forced into [0, 1] (NaN, inf, wrong type -> 0)."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return number if 0.0 <= number <= 1.0 else 0.0


def backoff_s(retry_number: int, jitter: object = 0.0) -> float:
    """Wait before retry ``retry_number`` (1-based) after a 5xx/connection error, in seconds.

    0.5 s doubling, plus up to 25% jitter, never above 5 s. The exponent is clamped first.
    """
    exponent = min(max(int(retry_number) - 1, 0), MAX_EXPONENT)
    base = min(BACKOFF_BASE_S * (2**exponent), MAX_WAIT_S)
    return min(base * (1.0 + JITTER_FRACTION * _unit(jitter)), MAX_WAIT_S)


def timeout_backoff_s(retry_number: int, retry_delay_ms: object) -> float:
    """Wait before a timeout retry: ``retry_delay_ms`` doubling, no jitter, at most 5 s."""
    try:
        base = float(retry_delay_ms) / 1000  # type: ignore[arg-type]
    except (TypeError, ValueError):
        base = DEFAULT_RETRY_DELAY_MS / 1000
    if not 0 <= base < float("inf"):
        base = DEFAULT_RETRY_DELAY_MS / 1000
    exponent = min(max(int(retry_number) - 1, 0), MAX_EXPONENT)
    return min(base * (2**exponent), MAX_WAIT_S)


def _has_tls_error(exc: BaseException) -> bool:
    seen = 0
    while exc is not None and seen < 8:
        if isinstance(exc, ssl.SSLError):
            return True
        exc = exc.__cause__ or exc.__context__  # type: ignore[assignment]
        seen += 1
    return False


def classify(exc: BaseException) -> tuple[str, int | None] | None:
    """``(kind, http_status)`` when ``exc`` is a transient failure worth a retry, else None.

    Never raises: anything unrecognised is not retried (fail closed).
    """
    try:
        if isinstance(exc, APIError):
            status = exc.status_code
            if status in RETRY_STATUSES:
                return KIND_STATUS, status
            return None
        if isinstance(exc, httpx.TimeoutException):
            return KIND_TIMEOUT, None
        if _has_tls_error(exc):
            return None
        if isinstance(
            exc, (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError, socket.gaierror)
        ):
            return KIND_CONNECTION, None
    except Exception:  # noqa: BLE001 - fail closed
        return None
    return None


class RetryBudget:
    """The retries one GET may still take: counts, caps and the total waiting time.

    One budget per logical request, shared by timeouts, 502/503/504 and connection errors
    (a 429 is not counted: the client waits it out on its own). Timeouts are additionally
    bounded by ``Config.max_retries``.
    """

    def __init__(self, max_total: int, max_timeouts: int):
        self.max_total = max(0, min(int(max_total), MAX_GET_RETRIES_LIMIT))
        self.max_timeouts = max(0, min(int(max_timeouts), self.max_total))
        self.used = 0
        self.timeouts = 0
        self.waited = 0.0

    def take(
        self,
        kind: str,
        *,
        retry_after: float | None = None,
        retry_delay_ms: object = DEFAULT_RETRY_DELAY_MS,
        jitter: object = 0.0,
    ) -> float | None:
        """Spend one retry and return the seconds to wait, or None when the budget is spent."""
        if self.used >= self.max_total:
            return None
        if kind == KIND_TIMEOUT and self.timeouts >= self.max_timeouts:
            return None
        remaining = MAX_TOTAL_WAIT_S - self.waited
        if remaining <= 0:
            return None
        retry_number = self.used + 1
        if kind == KIND_TIMEOUT:
            wait = timeout_backoff_s(retry_number, retry_delay_ms)
        elif retry_after is not None:
            wait = retry_after
        else:
            wait = backoff_s(retry_number, jitter)
        wait = min(wait, remaining)
        self.used += 1
        if kind == KIND_TIMEOUT:
            self.timeouts += 1
        self.waited += wait
        return wait


def _plan(
    exc: BaseException,
    budget: RetryBudget,
    retry_delay_ms: object,
    jitter: Callable[[], float],
    now: Callable[[], datetime] | None,
) -> tuple[float, str] | None:
    """The ``(wait_seconds, reason)`` for the next retry after ``exc``, or None to give up."""
    found = classify(exc)
    if found is None:
        return None
    kind, status = found
    retry_after = None
    if kind == KIND_STATUS:
        headers = getattr(exc, "headers", None) or {}
        value = None
        if isinstance(headers, dict):
            for key, item in headers.items():
                if isinstance(key, str) and key.lower() == HEADER_RETRY_AFTER.lower():
                    value = item
                    break
        retry_after = parse_retry_after(value, now() if now else None)
    wait = budget.take(
        kind, retry_after=retry_after, retry_delay_ms=retry_delay_ms, jitter=jitter()
    )
    if wait is None:
        return None
    reason = {KIND_STATUS: f"HTTP {status}", KIND_TIMEOUT: "timeout"}.get(
        kind, "connection error"
    )
    logger.warning(
        "GET retry %d/%d after %s: waiting %d ms", budget.used, budget.max_total, reason,
        round(wait * 1000),
    )  # fmt: skip
    return wait, reason


def run_get_sync(
    do: Callable[[], Any],
    budget: RetryBudget,
    *,
    retry_delay_ms: object,
    sleep: Callable[[float], Any],
    jitter: Callable[[], float],
    acquire: Callable[[], Any],
    now: Callable[[], datetime] | None = None,
) -> Any:
    """Run ``do`` (one fresh request per call), retrying transient failures within ``budget``.

    When the budget is spent the error of the last attempt is raised unchanged. Cancellation
    (``KeyboardInterrupt``) is a ``BaseException`` and is never caught here.
    """
    while True:
        try:
            return do()
        except Exception as exc:
            plan = _plan(exc, budget, retry_delay_ms, jitter, now)
            if plan is None:
                raise
        sleep(plan[0])
        acquire()


async def run_get_async(
    do: Callable[[], Awaitable[Any]],
    budget: RetryBudget,
    *,
    retry_delay_ms: object,
    sleep: Callable[[float], Awaitable[Any]],
    jitter: Callable[[], float],
    acquire: Callable[[], Awaitable[Any]],
    now: Callable[[], datetime] | None = None,
) -> Any:
    """Async twin of :func:`run_get_sync`; ``asyncio.CancelledError`` is never swallowed."""
    while True:
        try:
            return await do()
        except Exception as exc:
            plan = _plan(exc, budget, retry_delay_ms, jitter, now)
            if plan is None:
                raise
        await sleep(plan[0])
        await acquire()
