"""Configuration for SSI SDK."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field, fields

from ssi_sdk.constant import (
    DEFAULT_API_URL,
    DEFAULT_MAX_GET_RETRIES,
    DEFAULT_MAX_RETRIES,
    DEFAULT_OTP_POLL_INTERVAL_MS,
    DEFAULT_OTP_POLL_MAX_WAIT_MS,
    DEFAULT_RATE_LIMIT_PER_SECOND,
    DEFAULT_RETRY_DELAY_MS,
    DEFAULT_STREAMING_URL,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_TRADING_API_DOMAIN,
    DEFAULT_TRADING_WS_DOMAIN,
    MAX_BATCH_ORDERS,
    MAX_GET_RETRIES_LIMIT,
    TRADING_WS_PATH,
)
from ssi_sdk.exceptions import ValidationError

# Endpoint fields and their defaults: not passed, ``None`` or blank all mean the default.
_ENDPOINT_DEFAULTS = {
    "api_url": DEFAULT_API_URL,
    "streaming_url": DEFAULT_STREAMING_URL,
    "trading_api_domain": DEFAULT_TRADING_API_DOMAIN,
    "trading_ws_domain": DEFAULT_TRADING_WS_DOMAIN,
}

# One language tag only: ASCII letters, digits and ``-``, at most 35 characters. Anything else
# (spaces, CR/LF, ``,`` ``;`` ``=``, control or non-ASCII characters) could split the header or
# smuggle a second one, so it is refused rather than cleaned up.
_ACCEPT_LANGUAGE_RE = re.compile(r"[A-Za-z0-9-]{1,35}")


def _check_accept_language(value: object) -> str | None:
    """Validate ``Config.accept_language``: ``None`` or blank means not sent.

    Raises:
        ValidationError: If it is not a single language tag (the message never shows the value).
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str) or _ACCEPT_LANGUAGE_RE.fullmatch(value) is None:
        raise ValidationError(
            "accept_language must be one language tag such as 'vi' or 'en-US': "
            "ASCII letters, digits and '-', at most 35 characters"
        )
    return value


def _check_max_get_retries(value: object) -> int:
    """Validate ``Config.max_get_retries``: ``None`` means the default (3).

    Raises:
        ValidationError: If it is not an ``int`` (``bool``, ``float`` and ``str`` are refused)
            between 0 and 10 (the message never shows the value).
    """
    if value is None:
        return DEFAULT_MAX_GET_RETRIES
    if type(value) is not int or not 0 <= value <= MAX_GET_RETRIES_LIMIT:
        raise ValidationError(
            f"max_get_retries must be an integer between 0 and {MAX_GET_RETRIES_LIMIT}"
        )
    return value


# ``download_hosts``: at most this many entries, each ``host`` or ``host:port`` (ASCII).
MAX_DOWNLOAD_HOSTS = 16
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DOMAIN_RE = re.compile(_LABEL + r"(?:\." + _LABEL + r")*")
_PORT_RE = re.compile(r"[0-9]{1,5}")


def _bad_download_hosts(detail: str) -> ValidationError:
    # Never shows the offending value (it may be a link, a token or attacker-chosen text).
    return ValidationError(
        "download_hosts must be a list of at most "
        f"{MAX_DOWNLOAD_HOSTS} ASCII 'host' or 'host:port' entries (no scheme, path, user info, "
        f"space or control character); {detail}"
    )


def _check_download_host(entry: object) -> str:
    """One entry, normalised (host lower-cased, IDNA-checked); ``ValidationError`` otherwise."""
    if not isinstance(entry, str) or not entry or len(entry) > 270 or not entry.isascii():
        raise _bad_download_hosts("an entry is not valid")
    if not all(0x21 <= ord(c) <= 0x7E for c in entry):  # no space, control or DEL
        raise _bad_download_hosts("an entry is not valid")
    port = ""
    if entry.startswith("["):  # IPv6 literal: [::1] or [::1]:8443
        end = entry.find("]")
        host, rest = (entry[1:end], entry[end + 1 :]) if end > 0 else ("", "x")
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise _bad_download_hosts("an entry is not valid") from None
        if rest and not rest.startswith(":"):
            raise _bad_download_hosts("an entry is not valid")
        port = rest[1:] if rest else ""
        shown = f"[{host.lower()}]"
        has_port = bool(rest)
    else:
        host, sep, port = entry.partition(":")
        has_port = bool(sep)
        if ":" in port:
            raise _bad_download_hosts("an entry is not valid")
        try:
            ipaddress.IPv4Address(host)
            is_ip = True
        except ValueError:
            is_ip = False
        if not is_ip:
            if not _DOMAIN_RE.fullmatch(host) or len(host) > 253:
                raise _bad_download_hosts("an entry is not valid")
            try:
                host.encode("idna")
            except UnicodeError:
                raise _bad_download_hosts("an entry is not valid") from None
        shown = host.lower()
    if has_port:
        if not _PORT_RE.fullmatch(port) or not 1 <= int(port) <= 65535:
            raise _bad_download_hosts("an entry is not valid")
        shown = f"{shown}:{int(port)}"
    return shown


def _check_download_hosts(value: object) -> tuple[str, ...]:
    """Validate ``Config.download_hosts``: ``None`` means none. A list or tuple, not a bare str."""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > MAX_DOWNLOAD_HOSTS:
        raise _bad_download_hosts("the value is not a list of that size")
    out: list[str] = []
    for entry in value:
        host = _check_download_host(entry)
        if host not in out:
            out.append(host)
    return tuple(out)


@dataclass(repr=False)
class Config:
    """SDK configuration.

    ``api_url``, ``streaming_url``, ``trading_api_domain`` and ``trading_ws_domain`` fall back
    to their defaults (``ssi_sdk.constant``) when not passed, ``None`` or blank.

    Attributes:
        client_id: Client ID for API authentication (optional, can be set via env var).
        api_url: Base URL for the SSI REST API.
        streaming_url: URL for the SSI WebSocket streaming endpoint.
        trading_api_domain: URL of the trading REST API (orders, FCO, account, portfolio), like
            ``api_url`` with its ``https://``. While it stays at the default it follows ``api_url``
            (so changing only ``api_url`` moves trading too); set another host to split them.
            Empty means the same, and a bare ``host[:port]`` gets ``https://``. Auth and market data
            always use ``api_url``. Change it if SSI moves trading to another domain.
        trading_ws_domain: URL of the trading WebSocket, like ``streaming_url`` with
            its ``wss://`` (default ``wss://api.ssi.com.vn/ws/v3/trading``; its host differs from
            ``streaming_url``'s). A bare ``host[:port]`` gets ``wss://`` and ``/ws/v3/trading``;
            a URL without a path gets the path. Change it if SSI renames the domain.
        api_key: API key for API authentication.
        api_secret: API secret for API authentication.
        private_key: Private key for API authentication.
        timeout_ms: Request timeout in milliseconds.
        max_retries: Maximum number of retry attempts after a timeout (POST/PUT/DELETE are not
            retried unless asked). For a GET it counts against ``max_get_retries`` too, so a GET
            never retries more than ``max_get_retries`` times in all.
        retry_delay_ms: Base delay in milliseconds between timeout retries (exponential backoff,
            at most 5 s per wait).
        rate_limit_per_second: Maximum requests per second (0 = unlimited).
        log_level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        max_batch_orders: Most orders in one batch request. The SDK default is 20. The server's
            limit (``MaxBatchOrderCount``) is set per environment (code default 50, production
            value not confirmed): set this to match it. Bigger batches are refused locally.
        proxy: Proxy URL (e.g. 'http://user:pass@host:port' or 'socks5://host:port').
        user_agent: Optional User-Agent for HTTP requests and order payloads.
        auto_reconnect: Re-open a dropped streaming socket automatically.
        otp_poll_interval_ms: Milliseconds between Smart OTP approval polls.
        otp_poll_max_wait_ms: Total milliseconds to keep polling for Smart OTP approval.
        accept_language: Optional ``Accept-Language`` header for REST requests; ``None`` (the
            default) or blank sends none, as before. One language tag only, ASCII letters,
            digits and ``-``, at most 35 characters (``"vi"``, ``"en"``, ``"en-US"``); anything
            else raises ``ValidationError`` at once, without echoing the value. The server
            looks for ``vi`` and answers in English otherwise. Errors 403 (missing scope) and
            429 are always in English. Streaming and trading WebSocket do not send it.
        max_get_retries: How many times a REST GET is retried after the first call (default 3,
            so at most 4 calls) on HTTP 502/503/504, a network-level connection error or a
            timeout, all sharing this one budget. ``0`` turns the retry off (timeouts too). Only
            GET is ever retried; never POST/PUT/DELETE/PATCH, 4xx, 500 or 429 (which keeps its
            own wait). Waits grow from 0.5 s with jitter (at most 5 s each, 15 s in all); a valid
            ``Retry-After`` on 502/503/504 is honoured up to 10 s. Must be an ``int`` from 0 to
            10 (``None`` means the default); anything else raises ``ValidationError`` at once,
            without echoing the value.
        download_hosts: Hosts besides ``api_url``'s own that an OHLC file link may point at
            (``download_ohlc_*``); the access token is sent to them. Default empty: only the
            ``api_url`` host. Each entry is ``host`` or ``host:port``, ASCII (a domain is checked
            as IDNA), with no scheme, path, user info, space or control character; at most 16.
            An IP literal is accepted only when listed here. Anything else raises
            ``ValidationError`` at once, without echoing the value.
    """

    client_id: str = ""
    api_url: str = DEFAULT_API_URL
    streaming_url: str = DEFAULT_STREAMING_URL
    trading_api_domain: str = DEFAULT_TRADING_API_DOMAIN
    trading_ws_domain: str = DEFAULT_TRADING_WS_DOMAIN
    api_key: str = ""
    api_secret: str = field(default="", repr=False)
    private_key: str = field(default="", repr=False)
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_delay_ms: int = DEFAULT_RETRY_DELAY_MS
    rate_limit_per_second: int = DEFAULT_RATE_LIMIT_PER_SECOND
    log_level: str = "INFO"
    max_batch_orders: int = MAX_BATCH_ORDERS
    proxy: str | None = None
    user_agent: str | None = None
    auto_reconnect: bool = True
    otp_poll_interval_ms: int = DEFAULT_OTP_POLL_INTERVAL_MS
    otp_poll_max_wait_ms: int = DEFAULT_OTP_POLL_MAX_WAIT_MS
    accept_language: str | None = None
    max_get_retries: int = DEFAULT_MAX_GET_RETRIES
    download_hosts: tuple[str, ...] = ()

    def __setattr__(self, name: str, value: object) -> None:
        """Validate ``accept_language``, ``max_get_retries``, ``download_hosts`` on assignment."""
        if name == "accept_language":
            value = _check_accept_language(value)
        elif name == "max_get_retries":
            value = _check_max_get_retries(value)
        elif name == "download_hosts":
            value = _check_download_hosts(value)
        super().__setattr__(name, value)

    def __repr__(self) -> str:
        from ssi_sdk.utils.redact import mask, safe_url

        shown = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name not in ("api_secret", "private_key")
        }
        if shown["api_key"]:
            shown["api_key"] = mask(shown["api_key"])
        if shown["proxy"]:
            shown["proxy"] = safe_url(shown["proxy"])
        return f"Config({', '.join(f'{k}={v!r}' for k, v in shown.items())})"

    def __post_init__(self) -> None:
        """Fill the four endpoints that were left out, ``None`` or blank with their defaults."""
        for name, default in _ENDPOINT_DEFAULTS.items():
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                setattr(self, name, default)
        if not isinstance(self.max_batch_orders, int) or self.max_batch_orders < 1:
            self.max_batch_orders = MAX_BATCH_ORDERS

    @property
    def trading_api_url(self) -> str:
        """Base URL of the trading REST API: ``trading_api_domain``, or ``api_url`` when that is
        empty or still the default (so it follows ``api_url``).

        A bare ``host`` or ``host:port`` becomes ``https://host``; a value with ``http://`` /
        ``https://`` keeps its scheme. Any path or trailing slash is dropped.

        Raises:
            ValidationError: If the value has a scheme other than ``http``/``https``.
        """
        value = (self.trading_api_domain or "").strip()
        if not value or value.rstrip("/") == DEFAULT_TRADING_API_DOMAIN:
            return self.api_url.rstrip("/")
        if "://" not in value:
            value = f"https://{value}"
        scheme, rest = value.split("://", 1)
        if scheme.lower() not in ("http", "https"):
            raise ValidationError(f"trading_api_domain must be http(s), got '{scheme}://'")
        return f"{scheme.lower()}://{rest.split('/', 1)[0]}"

    @property
    def trading_ws_url(self) -> str:
        """The trading WebSocket URL built from ``trading_ws_domain`` (always ``wss://``).

        ``"api.ssi.com.vn"`` -> ``wss://api.ssi.com.vn/ws/v3/trading``; ``"host:8443"`` keeps the
        port; a value that already starts with ``wss://`` is used as is (the path is appended only
        when the value has none).
        """
        value = (self.trading_ws_domain or "").strip().rstrip("/")
        if "://" not in value:
            value = f"wss://{value}"
        scheme_end = value.index("://") + 3
        if "/" not in value[scheme_end:]:
            value += TRADING_WS_PATH
        return value
