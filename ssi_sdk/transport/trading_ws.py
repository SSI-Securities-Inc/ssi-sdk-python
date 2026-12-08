"""Client for the trading WebSocket (``/ws/v3/trading``): orders over a socket.

It is not wired into the ``Trading``/``Stream`` facades; connect explicitly with
``ssi_sdk.trading_ws`` / ``ssi_sdk.async_trading_ws``. Frame format::

    {"id": "<non-empty>", "method": "order.place", "params": {...},
     "signature": "<hex or base64>", "timestamp": <epoch ms>}

Rules enforced here:

* ``params`` is serialized **once**; that exact text is signed (RSA-SHA256; hex by
  default, see ``signature_encoding``) and inserted
  verbatim into the frame. Re-serializing it after signing changes the bytes and the server
  answers 401013.
* A command is sent **once**. When the server refuses its signature (401006/401008/401013)
  the :class:`TradingWSError` goes straight to the caller; the command is never re-sent, not
  even in the other encoding.
* Commands that change state (orders, FCO place/cancel) need a private key; without one nothing
  is sent (fail closed). Queries are not signed.
* One id can receive several frames (an immediate ``PD`` ack, later a ``status: 200`` frame
  with the order event), so responses are delivered through a per-id queue.
* A command that times out is **never** retried: it may already have been accepted.
  Reconcile through the ``order.<account>`` event stream or ``query.orderBook``.
* Only ``wss://``. The bearer token goes in the header; params, signatures, tokens and account
  numbers are never logged.
* The server accepts the socket first (HTTP 101) and refuses *afterwards* with a
  ``{"code": 401|403|429|500, "msg": ...}`` frame, so ``connect()`` waits a short grace period
  for it.
* The only config is the domain, ``Config.trading_ws_domain`` (-> ``Config.trading_ws_url``);
  the other tunables are optional keyword arguments of the clients.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import queue as thread_queue
import secrets
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

import websocket as ws_sync
from websockets.asyncio.client import connect as ws_async_connect

from ssi_sdk.constant import (
    AUTH_SCHEME_BEARER,
    DEFAULT_USER_AGENT,
    HEADER_AUTHORIZATION,
    HEADER_USER_AGENT,
    MAX_BATCH_ORDERS,
    WS_THREAD_JOIN_TIMEOUT_MS,
)
from ssi_sdk.exceptions import TradingWSError, ValidationError, WebSocketError
from ssi_sdk.models.trading_ws_ack import SubscribeAckResult, subscribe_ack_from_frame
from ssi_sdk.transport.close_info import (
    CloseInfo,
    close_args_of_frame,
    close_info_of,
    describe_close,
    log_close,
    make_close_info,
    notify_close,
)
from ssi_sdk.transport.websocket_client import _require_wss
from ssi_sdk.utils.crypto import sign

logger = logging.getLogger("ssi_sdk.transport.trading_ws")

SignatureEncoding = Literal["auto", "base64", "hex"]  # what the caller may ask for
WireEncoding = Literal["base64", "hex"]  # what a signature actually is

__all__ = [
    "SignatureEncoding",
    "WireEncoding",
    "AsyncTradingWSClient",
    "MAX_BATCH_ORDERS",
    "MUTATING_METHODS",
    "TradingEvent",
    "TradingEventKind",
    "TradingWSClient",
    "TradingWSError",
    "TradingWSResponse",
]

# Methods the server requires a signature for (matched case-insensitively).
MUTATING_METHODS = frozenset(
    {
        "order.place",
        "order.amend",
        "order.cancel",
        "order.batchnew",
        "order.batchcancel",
        "fco.place",
        "fco.cancel",
    }
)



@dataclass
class TradingWSResponse:
    """A success frame: ``{"id", "method", "status": 200, "result", "rateLimit", ...}``.

    ``received_time`` and ``server_processing_time`` (milliseconds the server spent on the
    command) are only present on a frame that answers a command directly; they are ``None`` on
    pushes, subscribe acks and refusals.
    """

    id: str = ""
    method: str = ""
    status: int = 200
    result: Any = None
    rate_limit: dict[str, Any] = field(default_factory=dict)
    received_time: int | None = None
    server_processing_time: float | None = None

    @classmethod
    def from_frame(cls, frame: dict[str, Any]) -> TradingWSResponse:
        """Build a response from a decoded frame; every key is optional."""
        rate_limit = frame.get("rateLimit")
        try:
            status = int(frame.get("status", 200))
        except (TypeError, ValueError):
            status = 200
        return cls(
            id=str(frame.get("id") or ""),
            method=str(frame.get("method") or ""),
            status=status,
            result=frame.get("result"),
            rate_limit=rate_limit if isinstance(rate_limit, dict) else {},
            received_time=frame.get("receivedTime"),
            server_processing_time=_opt_finite_number(frame.get("serverProcessingTime")),
        )


def _opt_finite_number(value: Any) -> float | None:
    """A finite JSON number as ``float``; ``None`` for anything else, never raises.

    That covers absent, null, text, bool, NaN, inf and an integer too large for a ``float``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


class TradingEventKind(str, Enum):
    """What a broadcast frame is about, from the prefix of its topic."""

    ORDER = "order"
    PORTFOLIO = "portfolio"
    UNKNOWN = "unknown"


@dataclass
class TradingEvent:
    """A broadcast frame ``{"channel", "topic", "data"}`` (an order or portfolio push).

    The raw frame still reaches ``on_event`` unchanged; build this model from it with
    :meth:`from_frame`. ``data`` stays raw. ``topic`` and ``data`` can hold account numbers, so
    they are left out of ``repr()``.
    """

    channel: str = ""
    topic: str = field(default="", repr=False)
    data: Any = field(default=None, repr=False)
    kind: TradingEventKind = TradingEventKind.UNKNOWN

    @staticmethod
    def kind_of(topic: str | None) -> TradingEventKind:
        """Classify a topic by its ``order.`` / ``portfolio.`` prefix (case-insensitive)."""
        if not isinstance(topic, str):
            return TradingEventKind.UNKNOWN
        lowered = topic.lower()
        if lowered.startswith("order."):
            return TradingEventKind.ORDER
        if lowered.startswith("portfolio."):
            return TradingEventKind.PORTFOLIO
        return TradingEventKind.UNKNOWN

    @classmethod
    def from_frame(cls, frame: Any) -> TradingEvent | None:
        """Build an event from a decoded frame; never raises.

        Returns:
            The event, or ``None`` when the frame is not a broadcast (``channel`` and ``topic``
            must both be text). An unrecognised topic gives ``kind == UNKNOWN``.
        """
        if not isinstance(frame, dict):
            return None
        channel, topic = frame.get("channel"), frame.get("topic")
        if not isinstance(channel, str) or not isinstance(topic, str):
            return None
        return cls(channel=channel, topic=topic, data=frame.get("data"), kind=cls.kind_of(topic))


def _json_number(value: Any) -> Any:
    """``json.dumps`` hook: a ``Decimal`` goes out as a plain JSON number (int if whole)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def build_command(
    method: str,
    params: dict[str, Any],
    private_key: str | None,
    request_id: str,
    timestamp: float,
    encoding: WireEncoding = "hex",
) -> str:
    """Build the text of one command frame.

    ``params`` is serialized once; the same text is signed and then inserted as is.

    Raises:
        WebSocketError: If the method needs a signature and there is no private key, or the
            id is empty.
    """
    if not request_id:
        raise WebSocketError("a command needs a non-empty id")
    params_text = json.dumps(
        params, separators=(",", ":"), ensure_ascii=False, default=_json_number
    )
    signature_part = ""
    if method.lower() in MUTATING_METHODS:
        if not private_key:
            raise WebSocketError("private_key is required for trading commands that change state")
        signature_part = ',"signature":' + json.dumps(sign(params_text, private_key, encoding))
    return (
        '{"id":'
        + json.dumps(request_id)
        + ',"method":'
        + json.dumps(method)
        + ',"params":'
        + params_text
        + signature_part
        + ',"timestamp":'
        + str(int(timestamp))
        + "}"
    )


_SIGNATURE_CODES = {"401006", "401008", "401013"}


def unwrap(frame: dict[str, Any], encoding_hint: str | None = None) -> dict[str, Any]:
    """Return a success frame, or raise :class:`TradingWSError` for an error frame.

    Error frames look like ``{"id", "status": 4xx | "error", "error": {"code", "message"}}``
    (``fco.*`` answers ``status: "error"`` with ``error.code: "FCO_ERROR"``).
    A refused signature (401006/401008/401013) keeps the server's status and code; with
    ``encoding_hint`` the message also says how it was signed (never the signature or the key).
    """
    error = frame.get("error")
    try:
        status = int(frame.get("status", 200))
    except (TypeError, ValueError):
        status = 0  # "error"
    if error or status >= 400:
        detail = error if isinstance(error, dict) else {}
        code, message = str(detail.get("code", "")), str(detail.get("message", ""))
        if encoding_hint and code in _SIGNATURE_CODES:
            message += _signature_hint(encoding_hint)
        raise TradingWSError(status, code, message)
    return frame


def _wire_encoding(signature_encoding: str) -> WireEncoding:
    """The one encoding a client signs with: ``"auto"`` means hex (fixed, never switched)."""
    return "hex" if signature_encoding == "auto" else signature_encoding  # type: ignore[return-value]


def _signature_hint(encoding: str) -> str:
    """Text added to a refused-signature error: how it was signed, and that it was not re-sent."""
    if encoding == "base64":
        return (
            " (signature rejected: signed as base64, not re-sent; the server verifies hex "
            "signatures: use signature_encoding='auto' or 'hex')"
        )
    return (
        f" (signature rejected: signed as {encoding}, not re-sent; check that Config.private_key "
        "is the key registered for this API key)"
    )


def is_rejection(frame: dict[str, Any]) -> bool:
    """A post-upgrade refusal: ``{"code": 401|403|429|500, "msg": ...}`` with no ``id``."""
    return "id" not in frame and "code" in frame and ("msg" in frame or "message" in frame)


def rejection_error(frame: dict[str, Any]) -> TradingWSError:
    """The error for a refusal frame (401 token, 403 missing ``tradingws:*:*``, 429 limit)."""
    try:
        status = int(frame.get("code") or 0)
    except (TypeError, ValueError):
        status = 0
    message = str(frame.get("msg") or frame.get("message") or "")
    return TradingWSError(status, str(frame.get("code", "")), message)


def _decode(raw: Any) -> dict[str, Any] | None:
    """Decode a frame; anything that is not a JSON object is dropped (content never logged)."""
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Dropped a non-JSON trading frame (%d bytes)", len(raw or ""))
        return None
    return frame if isinstance(frame, dict) else None


def _recv_text(ws: Any) -> tuple[Any, tuple[int, str] | None]:
    """Next message from a sync socket: ``(text, None)``, or ``(None, (code, reason))`` when the
    peer sent a close frame.

    ``WebSocket.recv()`` swallows the close frame (it returns ``""`` for it), so a real
    ``websocket-client`` socket is read frame by frame to keep the code and reason. Anything
    else (a test double) keeps the plain ``recv()``.
    """
    if not isinstance(ws, ws_sync.WebSocket):
        return ws.recv(), None
    with ws.readlock:
        opcode, frame = ws.recv_data_frame()
    if opcode == ws_sync.ABNF.OPCODE_CLOSE:
        return None, close_args_of_frame(frame)
    if opcode == ws_sync.ABNF.OPCODE_TEXT:
        data = frame.data
        return (data.decode("utf-8") if isinstance(data, bytes) else data), None
    return (frame.data if opcode == ws_sync.ABNF.OPCODE_BINARY else ""), None


def _closed_message(info: CloseInfo | None) -> str:
    """Error text of a command that was still waiting when the connection ended.

    With a close the server (or the network) caused it ends in ``(code 1008, reason "...")``;
    the reason is already cleaned and short. The error class stays ``WebSocketError``.
    """
    message = "connection closed before the response arrived"
    return message if info is None else f"{message} ({describe_close(info)})"


#: ``TradingWSError.error_code`` of a subscribe whose ack says ``status: "error"``.
SUBSCRIBE_ERROR_CODE = "SUBSCRIBE_ERROR"
_SUBSCRIBE_REFUSED = "subscribe refused by the server"
_SUBSCRIBE_UNRECOGNISED = "subscribe ack had an unrecognised status"
_MAX_ACK_TIMEOUT_MS = 2_147_483_647  # keeps the wait inside what threading and asyncio accept


def _ack_closed_message(info: CloseInfo | None) -> str:
    """Error text of a subscribe that was waiting for its ack when the connection ended."""
    message = "connection closed before the subscribe ack arrived"
    return message if info is None else f"{message} ({describe_close(info)})"


def _check_subscribe_args(channel: Any, topics: Any) -> tuple[str, list[str]]:
    """Validate before anything is sent; the messages are fixed and never echo the input."""
    if not isinstance(channel, str) or channel.strip() == "":
        raise ValidationError("channel must be a non-empty string")
    if (
        not isinstance(topics, (list, tuple))
        or len(topics) == 0
        or any(not isinstance(topic, str) or topic == "" for topic in topics)
    ):
        raise ValidationError("topics must be a non-empty list of non-empty strings")
    return channel, list(topics)


def _ack_timeout_s(timeout_ms: Any, default_s: float) -> float:
    """Seconds to wait for the ack: the client's request timeout, or ``timeout_ms`` when given."""
    if timeout_ms is None:
        return default_s
    if (
        isinstance(timeout_ms, bool)
        or not isinstance(timeout_ms, (int, float))
        or not math.isfinite(timeout_ms)
        or not 0 < timeout_ms <= _MAX_ACK_TIMEOUT_MS
    ):
        raise ValidationError("timeout_ms must be a number greater than 0")
    return timeout_ms / 1000


def _ack_matches(frame: dict[str, Any], method: str, channel: str) -> bool:
    """An ack has no ``id`` and echoes the method and channel that were sent (compared
    case-insensitively, as the server does). Anything else is not this subscribe's ack."""
    got_method, got_channel = frame.get("method"), frame.get("channel")
    return (
        "id" not in frame
        and isinstance(got_method, str)
        and isinstance(got_channel, str)
        and got_method.lower() == method.lower()
        and got_channel.lower() == channel.lower()
    )


def _ack_outcome(frame: dict[str, Any]) -> SubscribeAckResult | TradingWSError:
    """The result for an ack frame, or the error for ``status: "error"`` or an unknown status.

    FAIL CLOSED: only ``ok`` is a result; ``error`` and every other status is an error.

    Only categories and counts are logged: the topic names carry account numbers and the SDK
    drops them before anything else sees the text.
    """
    result = subscribe_ack_from_frame(frame)
    if result.rejected:
        summary = ", ".join(
            f"{item.category} x{'?' if item.count is None else item.count}"
            for item in result.rejected
        )
        logger.warning("Trading WebSocket subscribe was refused in part (%s)", summary)
    if result.unparsed:
        # the dropped text may hold topic names: say only that something was not understood
        logger.warning(
            "Trading WebSocket subscribe ack had text the SDK did not recognise (dropped)"
        )
    if result.status == "ok":
        return result
    if result.status == "error":
        # result.message is built by the SDK (never server text); if empty, a fixed text
        return TradingWSError(0, SUBSCRIBE_ERROR_CODE, result.message or _SUBSCRIBE_REFUSED)
    # any other status (the model maps it to "unknown"): not a subscribe, a fixed text only
    return TradingWSError(0, SUBSCRIBE_ERROR_CODE, _SUBSCRIBE_UNRECOGNISED)


class _AsyncAckWaiter:
    """The one subscribe that is waiting for its ack (async)."""

    def __init__(self, method: str, channel: str) -> None:
        self.method = method
        self.channel = channel
        self.future: asyncio.Future[SubscribeAckResult] = (
            asyncio.get_running_loop().create_future()
        )

    @property
    def done(self) -> bool:
        return self.future.done()

    def settle(self, outcome: SubscribeAckResult | BaseException) -> None:
        """First outcome wins; later ones are ignored."""
        if self.future.done():
            return
        if isinstance(outcome, BaseException):
            self.future.set_exception(outcome)
        else:
            self.future.set_result(outcome)


class _SyncAckWaiter:
    """The one subscribe that is waiting for its ack (threads)."""

    def __init__(self, method: str, channel: str) -> None:
        self.method = method
        self.channel = channel
        self.outcome: SubscribeAckResult | BaseException | None = None
        self._guard = threading.Lock()
        self._event = threading.Event()

    @property
    def done(self) -> bool:
        return self._event.is_set()

    def settle(self, outcome: SubscribeAckResult | BaseException) -> bool:
        """First outcome wins; returns whether this one was it."""
        with self._guard:
            if self._event.is_set():
                return False
            self.outcome = outcome
            self._event.set()
            return True

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout)


# ── async ────────────────────────────────────────────────────


class AsyncTradingWSClient:
    """Async client for the trading WebSocket (see the module docstring)."""

    def __init__(
        self,
        url: str,
        token_provider: Callable[[], Any],
        private_key: str | None = None,
        *,
        request_timeout_ms: float = 10_000,
        signature_encoding: SignatureEncoding = "auto",
        handshake_grace_ms: float = 500,
        respect_rate_limit: bool = True,
        max_rate_limit_wait_ms: float = 2_000,
        ping_interval_ms: float | None = 30_000,
        user_agent: str | None = None,
        connect_fn: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        """Create the client.

        Args:
            url: ``wss://<domain>/ws/v3/trading`` (``Config.trading_ws_url``).
            token_provider: Returns the access token (sync or async), called on ``connect``.
            private_key: Key for signing state-changing commands (``Config.private_key``).
            request_timeout_ms: Milliseconds to wait for a response before giving up (no retry).
            signature_encoding: ``"auto"`` (default) signs as hex, the form the server verifies
                (and REST uses); ``"hex"`` is the same, ``"base64"`` signs as base64. In every mode
                a command whose signature the server refuses (401006/401008/401013) raises
                :class:`TradingWSError` at once and is never re-sent (no fallback to the other
                encoding).
            handshake_grace_ms: Milliseconds ``connect()`` waits after the upgrade for the refusal frame the
                server sends *after* HTTP 101 (``{"code": 401|403|429|500, "msg": ...}``); 0 skips.
            respect_rate_limit: After a response with ``remaining == 0`` wait for its ``resetMs``
                (at most ``max_rate_limit_wait_ms``) before the next command, instead of getting a 429.
            max_rate_limit_wait_ms: Upper bound in milliseconds for that wait.
            ping_interval_ms: Send ``ping_pong`` this often (milliseconds) to notice a hung connection
                early; ``None`` disables it.
            user_agent: ``User-Agent`` of the upgrade request (default: the SDK's browser-like one;
                the gateway's firewall answers 403 to the bare library one).
            connect_fn: Coroutine factory that opens the socket (tests inject a fake).
            clock: Epoch-seconds clock for the command timestamp.
            sleep_fn: Awaitable sleep (tests inject a fake).
        Raises:
            WebSocketError: If ``url`` is not ``wss://``.
        """
        _require_wss(url)
        self._url = url
        self._token_provider = token_provider
        self._private_key = private_key
        self._timeout = request_timeout_ms / 1000
        self._connect_fn = connect_fn or ws_async_connect
        self._clock = clock or time.time
        self._ws: Any = None
        self._reader: asyncio.Task[None] | None = None
        self._ping_task: asyncio.Task[None] | None = None
        self._sleep = sleep_fn or asyncio.sleep
        self._encoding: WireEncoding = _wire_encoding(signature_encoding)
        self._user_agent = user_agent or DEFAULT_USER_AGENT
        self._grace = handshake_grace_ms / 1000
        self._respect_rate_limit = respect_rate_limit
        self._max_rate_wait = max_rate_limit_wait_ms / 1000
        self._ping_interval = None if ping_interval_ms is None else ping_interval_ms / 1000
        self._rejection: TradingWSError | None = None
        self._blocked_until = 0.0
        self._pending: dict[str, asyncio.Queue] = {}
        self._ack_waiter: _AsyncAckWaiter | None = None  # at most one: they run in turn
        self._ack_lock: asyncio.Lock | None = None  # made per event loop, see _get_ack_lock
        self._ack_lock_loop: asyncio.AbstractEventLoop | None = None
        self._closing = False
        self._last_close_info: CloseInfo | None = None
        self.on_event: Callable[[dict[str, Any]], Any] | None = None
        self.on_close: Callable[[CloseInfo], Any] | None = None
        self.rate_limit: dict[str, Any] = {}

    async def connect(self) -> None:
        """Open the socket with the bearer token in the header."""
        if self._ws is not None:
            return
        token = self._token_provider()
        if inspect.isawaitable(token):
            token = await token
        self._closing = False
        self._last_close_info = None
        self._rejection = None
        self._ws = await self._connect_fn(
            self._url,
            additional_headers={
                HEADER_AUTHORIZATION: f"{AUTH_SCHEME_BEARER}{token}",
                HEADER_USER_AGENT: self._user_agent,
            },
        )
        self._reader = asyncio.create_task(self._read_loop())
        # The server accepts the socket (101) and refuses afterwards: give that frame time to show.
        waited = 0.0
        while waited < self._grace and self._rejection is None and not self._reader.done():
            await self._sleep(0.05)
            waited += 0.05
        if self._rejection is not None:
            error = self._rejection
            await self.close()
            raise error
        if self._ping_interval:
            self._ping_task = asyncio.create_task(self._ping_loop())

    async def _ping_loop(self) -> None:
        """Keep-alive: ping periodically so a hung connection is noticed early."""
        interval = self._ping_interval or 0.0
        try:
            while True:
                await self._sleep(interval)
                try:
                    await self.ping()
                except WebSocketError:
                    return
        except asyncio.CancelledError:
            pass

    async def close(self) -> None:
        """Close the socket and wake every waiter."""
        self._closing = True  # a close we start is not reported to ``on_close``
        ping, self._ping_task = self._ping_task, None
        if ping is not None:
            ping.cancel()
            await asyncio.gather(ping, return_exceptions=True)
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        ws, self._ws = self._ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        self._fail_pending()

    def _fail_pending(self, error: TradingWSError | None = None) -> None:
        for waiting in self._pending.values():
            waiting.put_nowait(error)  # wakes the waiter: refused, or the connection is gone
        self._pending.clear()
        ack = self._ack_waiter
        if ack is not None:
            ack.settle(
                error
                if isinstance(error, TradingWSError)
                else WebSocketError(_ack_closed_message(self._last_close_info))
            )

    @property
    def last_close_info(self) -> CloseInfo | None:
        """Close code + reason of the last close the server (or the network) caused.

        ``None`` before the first one; cleared by ``connect()``. A ``close()`` you call yourself
        is not recorded.
        """
        return self._last_close_info

    @property
    def is_connected(self) -> bool:
        """Whether the socket is open and the reader is running."""
        return self._ws is not None and self._reader is not None and not self._reader.done()

    @property
    def rejection(self) -> TradingWSError | None:
        """The refusal the server sent after the upgrade (401/403/429/500), if any."""
        return self._rejection

    def _new_id(self) -> str:
        while True:
            request_id = secrets.token_hex(8)  # CSPRNG
            if request_id not in self._pending:
                return request_id

    async def request_stream(self, method: str, params: dict[str, Any]) -> asyncio.Queue:
        """Send one command and return the queue that receives **every** frame with its id.

        The caller owns the queue and should release it with :meth:`forget` (or use
        :meth:`stream`). A ``None`` item means the connection closed; a
        :class:`TradingWSError` item means the server refused the connection.

        Raises:
            WebSocketError: If not connected, or a state-changing command has no private key.
        """
        if self._rejection is not None:
            raise self._rejection
        if self._ws is None:
            raise WebSocketError("not connected")
        if self._respect_rate_limit and self._blocked_until > self._clock():
            await self._sleep(self._blocked_until - self._clock())
        request_id = self._new_id()
        raw = build_command(
            method, params, self._private_key, request_id, self._clock() * 1000, self._encoding
        )
        waiting: asyncio.Queue = asyncio.Queue()
        self._pending[request_id] = waiting
        try:
            await self._ws.send(raw)
        except Exception as exc:
            self._pending.pop(request_id, None)
            raise WebSocketError(f"failed to send {method}: {type(exc).__name__}") from exc
        return waiting

    async def subscribe(self, channel: str, topics: list[str]) -> None:
        """Send a subscription frame (no ``id``, so the server treats it as a subscription).

        The ack ``{"method", "channel", "status", "message"}`` and the later events
        ``{"channel", "topic", "data"}`` carry no command id, so they arrive on ``on_event``.
        ``order.<account>`` requires an account the token owns (else the ack is ``Denied``).

        Raises:
            WebSocketError: If not connected.
        """
        await self._send_subscription("SUBSCRIBE", channel, topics)

    def _get_ack_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._ack_lock is None or self._ack_lock_loop is not loop:
            self._ack_lock, self._ack_lock_loop = asyncio.Lock(), loop
        return self._ack_lock

    async def subscribe_with_ack(
        self, channel: str, topics: list[str], timeout_ms: float | None = None
    ) -> SubscribeAckResult:
        """Subscribe and WAIT for the server's ack; :meth:`subscribe` is unchanged and does not wait.

        The ack is a frame without ``id`` whose ``method`` and ``channel`` match what was sent
        (compared case-insensitively, as the server does). It is consumed here and is not
        delivered to ``on_event``. A partial refusal is ``status == "ok"`` with
        ``partial=True`` and the categories in ``rejected``. These come from parsing the ack
        TEXT (the server gives no structured field), so a change of its wording can make them
        poorer. Only the count is given for ``Rejected``; for ``Invalid``/``Denied`` the server
        lists topic names (account numbers), which the SDK counts and drops.

        ``message`` of the result is never the server text: the SDK builds it from the parts it
        recognised, and drops the rest with ``unparsed=True``. No topic name reaches the result,
        an error or the log.

        Args:
            channel: Channel name, e.g. ``"TRADING"``.
            topics: Non-empty list of non-empty topic names.
            timeout_ms: Milliseconds to wait for the ack, counted from the send (time spent
                waiting for an earlier call does not count). Default: the client's
                ``request_timeout_ms``. Must be a number greater than 0.

        Returns:
            :class:`~ssi_sdk.models.trading_ws_ack.SubscribeAckResult`.

        Raises:
            ValidationError: ``channel``, ``topics`` or ``timeout_ms`` is invalid (nothing is sent).
            TradingWSError: The ack says ``status: "error"`` (``error_code == "SUBSCRIBE_ERROR"``,
                status 0; the text is the SDK-built summary, or a fixed text), the ack has a
                ``status`` other than ``ok``/``error`` (fixed text
                ``subscribe ack had an unrecognised status``; the value is not echoed), or the server
                refused the connection while waiting.
            WebSocketError: Not connected; no ack in time (the wait is released and the next call
                is not blocked); the connection closed while waiting (with the close code and
                reason when the server sent them); or the send failed.

        Notes:
            * KNOWN LIMIT: the ack has no ``id``, so it is matched only by method + channel. An
              ack that arrives AFTER a timeout can be taken as the ack of the NEXT call on the
              same channel. After a timeout, wait and re-check the subscription state before
              subscribing the channel again. Accepted, not fixed.
            * Calls run ONE AT A TIME in call order (the lock is not held while any callback of
              yours runs); a failure of one never blocks the next. A plain :meth:`subscribe`
              has the same wire form and is not part of the queue: do not run it on the same
              channel at the same time.
            * Do not await this from ``on_event``: the reader task that must receive the ack is
              the one running your callback, so it would only end in the timeout.
            * Never retried (a subscribe is not an order, but a repeat would double the ack).
        """
        channel, topics = _check_subscribe_args(channel, topics)
        timeout = _ack_timeout_s(timeout_ms, self._timeout)
        async with self._get_ack_lock():
            return await self._subscribe_ack_once(channel, topics, timeout)

    async def _subscribe_ack_once(
        self, channel: str, topics: list[str], timeout: float
    ) -> SubscribeAckResult:
        if self._rejection is not None:
            raise self._rejection
        if not self.is_connected:
            raise WebSocketError("not connected")
        waiter = _AsyncAckWaiter("SUBSCRIBE", channel)
        self._ack_waiter = waiter  # before the send: the ack may come back at once
        try:
            await self._send_subscription(waiter.method, channel, topics)
            return await asyncio.wait_for(waiter.future, timeout)
        except asyncio.TimeoutError:
            logger.warning("Trading WebSocket subscribe ack timed out (not retried)")
            raise WebSocketError("timed out waiting for the subscribe ack (not retried)") from None
        finally:
            if self._ack_waiter is waiter:
                self._ack_waiter = None
            if waiter.future.done() and not waiter.future.cancelled():
                waiter.future.exception()  # mark it read: no "never retrieved" noise

    def _take_ack(self, frame: dict[str, Any]) -> bool:
        """Hand ``frame`` to the waiting subscribe if it is its ack; returns whether it was taken
        (an ack of another method or channel, or one that comes too late, is not)."""
        waiter = self._ack_waiter
        if waiter is None or waiter.done or not _ack_matches(frame, waiter.method, waiter.channel):
            return False
        try:
            waiter.settle(_ack_outcome(frame))
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("Trading WebSocket subscribe ack could not be read")
            waiter.settle(WebSocketError("the subscribe ack could not be read"))
        return True

    async def unsubscribe(self, channel: str, topics: list[str]) -> None:
        """Remove topics subscribed with :meth:`subscribe`."""
        await self._send_subscription("UNSUBSCRIBE", channel, topics)

    async def ping(self) -> None:
        """Send ``PING_PONG``; the ack arrives on ``on_event``."""
        await self._send_frame({"method": "PING_PONG"})

    async def _send_subscription(self, method: str, channel: str, topics: list[str]) -> None:
        await self._send_frame({"method": method, "channel": channel, "topics": list(topics)})

    async def _send_frame(self, frame: dict[str, Any]) -> None:
        if self._ws is None:
            raise WebSocketError("not connected")
        try:
            await self._ws.send(json.dumps(frame))
        except Exception as exc:
            raise WebSocketError(f"failed to send: {type(exc).__name__}") from exc

    def forget(self, waiting: asyncio.Queue) -> None:
        """Stop routing frames to ``waiting``; later frames with that id go to ``on_event``."""
        for key, value in list(self._pending.items()):
            if value is waiting:
                del self._pending[key]

    @contextlib.asynccontextmanager
    async def stream(self, method: str, params: dict[str, Any]) -> AsyncIterator[asyncio.Queue]:
        """Send a command and yield its queue; the queue is released on exit."""
        waiting = await self.request_stream(method, params)
        try:
            yield waiting
        finally:
            self.forget(waiting)

    async def next_response(
        self, waiting: asyncio.Queue, timeout_ms: float | None = None
    ) -> TradingWSResponse:
        """Take the next frame from a command queue.

        Raises:
            TradingWSError: For an error frame.
            WebSocketError: On timeout (the command is NOT retried) or a closed connection.
        """
        try:
            frame = await asyncio.wait_for(
                waiting.get(), timeout_ms / 1000 if timeout_ms else self._timeout
            )
        except asyncio.TimeoutError as exc:
            raise WebSocketError("timed out waiting for a response (not retried)") from exc
        if isinstance(frame, TradingWSError):
            raise frame
        if frame is None:
            raise WebSocketError(_closed_message(self._last_close_info))
        response = TradingWSResponse.from_frame(unwrap(frame, self._encoding))
        self._note_rate_limit(response.rate_limit)
        return response

    def _note_rate_limit(self, rate_limit: dict[str, Any]) -> None:
        """Remember the quota; at ``remaining == 0`` hold the next command until the reset."""
        if not rate_limit:
            return
        self.rate_limit = rate_limit
        if rate_limit.get("remaining") == 0:
            reset = min(float(rate_limit.get("resetMs") or 0) / 1000, self._max_rate_wait)
            self._blocked_until = self._clock() + reset

    async def request(self, method: str, params: dict[str, Any]) -> TradingWSResponse:
        """Send one command and return its **first** response frame (the ack).

        For ``order.*`` the ack is ``orderStatus: "PD"``; the final result arrives later on
        ``order.<account>`` events. Use :meth:`stream` to also see the second frame with the
        same id.

        Never retried: the frame is sent exactly once. A refused signature
        (401006/401008/401013) raises :class:`TradingWSError` with the server's code at once;
        the command is not re-sent in any encoding.
        """
        async with self.stream(method, params) as waiting:
            return await self.next_response(waiting)

    async def _read_loop(self) -> None:
        ws = self._ws
        info: CloseInfo | None = None  # set only when the socket ended (not when we cancel it)
        try:
            async for message in self._ws:
                frame = _decode(message)
                if frame is None:
                    continue
                if is_rejection(frame):
                    self._rejection = rejection_error(frame)
                    self._fail_pending(self._rejection)
                    continue
                if self._take_ack(frame):
                    continue
                request_id = frame.get("id")
                waiting = self._pending.get(request_id) if isinstance(request_id, str) else None
                if waiting is not None:
                    waiting.put_nowait(frame)
                elif self.on_event is not None:
                    try:
                        result = self.on_event(frame)
                        if inspect.isawaitable(result):
                            await result
                    except Exception:  # pylint: disable=broad-exception-caught
                        logger.exception("Error in the on_event handler")
            info = close_info_of(ws)  # the iterator ends quietly on a normal close (1000/1001)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.debug("Trading WebSocket reader ended", exc_info=True)
            info = close_info_of(ws, exc)  # no close frame at all: 1006
        finally:
            self._reader_ended(info)

    def _reader_ended(self, info: CloseInfo | None) -> None:
        """Wake the waiting commands and, for a close the server or network caused, record it,
        log it and call ``on_close`` once. ``close()`` sets ``_closing`` first, so a close we
        start (or its late echo) never reaches the callback."""
        if info is not None and not self._closing:
            self._last_close_info = info  # before waking the waiters: their error carries it
        else:
            info = None
        self._fail_pending()
        if info is not None:
            log_close(logger, "Trading WebSocket", info)
            notify_close(self.on_close, info, logger, schedule=True)


# ── sync ─────────────────────────────────────────────────────


class TradingWSClient:
    """Synchronous client for the trading WebSocket (see the module docstring)."""

    def __init__(
        self,
        url: str,
        token_provider: Callable[[], str],
        private_key: str | None = None,
        *,
        request_timeout_ms: float = 10_000,
        signature_encoding: SignatureEncoding = "auto",
        handshake_grace_ms: float = 500,
        respect_rate_limit: bool = True,
        max_rate_limit_wait_ms: float = 2_000,
        ping_interval_ms: float | None = 30_000,
        user_agent: str | None = None,
        connect_fn: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        """Create the client (same arguments as :class:`AsyncTradingWSClient`).

        Raises:
            WebSocketError: If ``url`` is not ``wss://``.
        """
        _require_wss(url)
        self._url = url
        self._token_provider = token_provider
        self._private_key = private_key
        self._timeout = request_timeout_ms / 1000
        self._connect_fn = connect_fn or ws_sync.create_connection
        self._clock = clock or time.time
        self._sleep = sleep_fn or time.sleep
        self._encoding: WireEncoding = _wire_encoding(signature_encoding)
        self._user_agent = user_agent or DEFAULT_USER_AGENT
        self._grace = handshake_grace_ms / 1000
        self._respect_rate_limit = respect_rate_limit
        self._max_rate_wait = max_rate_limit_wait_ms / 1000
        self._ping_interval = None if ping_interval_ms is None else ping_interval_ms / 1000
        self._rejection: TradingWSError | None = None
        self._blocked_until = 0.0
        self._stop = threading.Event()
        self._ws: Any = None
        self._reader: threading.Thread | None = None
        self._pinger: threading.Thread | None = None
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending: dict[str, thread_queue.Queue] = {}
        self._ack_waiter: _SyncAckWaiter | None = None  # at most one: they run in turn
        self._ack_lock = threading.Lock()  # one subscribe with ack at a time
        self._reader_gone = False  # the reader has ended: nobody will deliver an ack
        self._closing = False
        self._last_close_info: CloseInfo | None = None
        self.on_event: Callable[[dict[str, Any]], Any] | None = None
        self.on_close: Callable[[CloseInfo], Any] | None = None
        self.rate_limit: dict[str, Any] = {}

    def connect(self) -> None:
        """Open the socket with the bearer token in the header."""
        if self._ws is not None:
            return
        token = self._token_provider()
        self._closing = False
        self._last_close_info = None
        self._rejection = None
        self._stop.clear()
        self._reader_gone = False
        self._ws = self._connect_fn(
            self._url,
            header=[
                f"{HEADER_AUTHORIZATION}: {AUTH_SCHEME_BEARER}{token}",
                f"{HEADER_USER_AGENT}: {self._user_agent}",
            ],
            timeout=self._timeout,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="ssi-trading-ws")
        self._reader.start()
        # The server accepts the socket (101) and refuses afterwards: give that frame time to show.
        waited = 0.0
        while waited < self._grace and self._rejection is None and self._reader.is_alive():
            self._sleep(0.05)
            waited += 0.05
        if self._rejection is not None:
            error = self._rejection
            self.close()
            raise error
        if self._ping_interval:
            self._pinger = threading.Thread(
                target=self._ping_loop, daemon=True, name="ssi-trading-ws-ping"
            )
            self._pinger.start()

    def _ping_loop(self) -> None:
        """Keep-alive: ping periodically so a hung connection is noticed early."""
        while not self._stop.wait(self._ping_interval):
            try:
                self.ping()
            except WebSocketError:
                return

    def close(self) -> None:
        """Close the socket, stop the reader and wake every waiter."""
        self._closing = True
        self._stop.set()
        ws, self._ws = self._ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                ws.close()
        pinger, self._pinger = self._pinger, None
        if pinger is not None and pinger is not threading.current_thread():
            pinger.join(timeout=WS_THREAD_JOIN_TIMEOUT_MS / 1000)
        reader, self._reader = self._reader, None
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=WS_THREAD_JOIN_TIMEOUT_MS / 1000)
        self._fail_pending()

    def _fail_pending(self, error: TradingWSError | None = None) -> None:
        with self._lock:
            waiting = list(self._pending.values())
            self._pending.clear()
        for item in waiting:
            item.put(error)  # wakes the waiter: refused, or the connection is gone
        ack = self._ack_waiter
        if ack is not None:
            ack.settle(
                error
                if isinstance(error, TradingWSError)
                else WebSocketError(_ack_closed_message(self._last_close_info))
            )

    @property
    def last_close_info(self) -> CloseInfo | None:
        """Close code + reason of the last close the server (or the network) caused.

        ``None`` before the first one; cleared by ``connect()``. A ``close()`` you call yourself
        is not recorded. Safe to read from any thread: the value is immutable and replaced in
        one assignment.
        """
        return self._last_close_info

    @property
    def is_connected(self) -> bool:
        """Whether the socket is open and the reader is running."""
        return self._ws is not None and self._reader is not None and self._reader.is_alive()

    @property
    def rejection(self) -> TradingWSError | None:
        """The refusal the server sent after the upgrade (401/403/429/500), if any."""
        return self._rejection

    def _new_id(self) -> str:
        while True:
            request_id = secrets.token_hex(8)  # CSPRNG
            if request_id not in self._pending:
                return request_id

    def request_stream(self, method: str, params: dict[str, Any]) -> thread_queue.Queue:
        """Send one command and return the queue that receives **every** frame with its id.

        The caller owns the queue and should release it with :meth:`forget` (or use
        :meth:`stream`). A ``None`` item means the connection closed; a
        :class:`TradingWSError` item means the server refused the connection.

        Raises:
            WebSocketError: If not connected, or a state-changing command has no private key.
        """
        if self._rejection is not None:
            raise self._rejection
        ws = self._ws
        if ws is None:
            raise WebSocketError("not connected")
        if self._respect_rate_limit and self._blocked_until > self._clock():
            self._sleep(self._blocked_until - self._clock())
        waiting: thread_queue.Queue = thread_queue.Queue()
        with self._lock:
            request_id = self._new_id()
            raw = build_command(
                method, params, self._private_key, request_id, self._clock() * 1000, self._encoding
            )
            self._pending[request_id] = waiting
        try:
            with self._send_lock:
                ws.send(raw)
        except Exception as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            raise WebSocketError(f"failed to send {method}: {type(exc).__name__}") from exc
        return waiting

    def subscribe(self, channel: str, topics: list[str]) -> None:
        """Send a subscription frame (no ``id``, so the server treats it as a subscription).

        The ack ``{"method", "channel", "status", "message"}`` and the later events
        ``{"channel", "topic", "data"}`` carry no command id, so they arrive on ``on_event``.
        ``order.<account>`` requires an account the token owns (else the ack is ``Denied``).

        Raises:
            WebSocketError: If not connected.
        """
        self._send_frame({"method": "SUBSCRIBE", "channel": channel, "topics": list(topics)})

    def subscribe_with_ack(
        self, channel: str, topics: list[str], timeout_ms: float | None = None
    ) -> SubscribeAckResult:
        """Subscribe and WAIT for the server's ack; :meth:`subscribe` is unchanged and does not wait.

        Same behaviour as :meth:`AsyncTradingWSClient.subscribe_with_ack`: the ack is a frame
        without ``id`` whose ``method`` and ``channel`` match (case-insensitively); it is
        consumed here and not delivered to ``on_event``. ``rejected``/``partial`` come from
        parsing the ack TEXT (only a count is given for ``Rejected``; for ``Invalid``/``Denied``
        the server lists topic names, which the SDK counts and drops). ``message`` is built by
        the SDK from recognised parts, never the server text (``unparsed=True`` when text was
        dropped); no topic name reaches the result, an error or the log.

        Args:
            channel: Channel name, e.g. ``"TRADING"``.
            topics: Non-empty list of non-empty topic names.
            timeout_ms: Milliseconds to wait for the ack, counted from the send. Default: the
                client's ``request_timeout_ms``. Must be a number greater than 0.

        Returns:
            :class:`~ssi_sdk.models.trading_ws_ack.SubscribeAckResult`.

        Raises:
            ValidationError: ``channel``, ``topics`` or ``timeout_ms`` is invalid (nothing is sent).
            TradingWSError: The ack says ``status: "error"`` (``error_code == "SUBSCRIBE_ERROR"``,
                status 0; the text is the SDK-built summary, or a fixed text), the ack has a
                ``status`` other than ``ok``/``error`` (fixed text
                ``subscribe ack had an unrecognised status``; the value is not echoed), or the server
                refused the connection while waiting.
            WebSocketError: Not connected; no ack in time (the wait is released and the next call
                is not blocked); the connection closed while waiting (with the close code and
                reason when the server sent them); or the send failed.

        Notes:
            * KNOWN LIMIT: the ack has no ``id``, so it is matched only by method + channel. An
              ack that arrives AFTER a timeout can be taken as the ack of the NEXT call on the
              same channel. After a timeout, wait and re-check the subscription state before
              subscribing the channel again. Accepted, not fixed.
            * Calls from several threads run ONE AT A TIME (a lock queues them; it is not held
              while any callback of yours runs); a failure of one never blocks the next. A plain
              :meth:`subscribe` has the same wire form and is not part of the queue: do not run
              it on the same channel at the same time.
            * Do not call this from ``on_event``: that callback runs on the reader thread, which
              is the one that must receive the ack, so it would only end in the timeout.
            * Never retried (a subscribe is not an order, but a repeat would double the ack).
        """
        channel, topics = _check_subscribe_args(channel, topics)
        timeout = _ack_timeout_s(timeout_ms, self._timeout)
        with self._ack_lock:
            return self._subscribe_ack_once(channel, topics, timeout)

    def _subscribe_ack_once(
        self, channel: str, topics: list[str], timeout: float
    ) -> SubscribeAckResult:
        if self._rejection is not None:
            raise self._rejection
        if not self.is_connected:
            raise WebSocketError("not connected")
        waiter = _SyncAckWaiter("SUBSCRIBE", channel)
        self._ack_waiter = waiter  # before the send: the ack may come back at once
        try:
            if self._closing or self._ws is None or self._reader_gone:
                # the connection ended between the check above and the line before: the
                # wake-up already ran and found no waiter
                raise WebSocketError(_ack_closed_message(self._last_close_info))
            self._send_frame({"method": waiter.method, "channel": channel, "topics": topics})
            if not waiter.wait(timeout) and waiter.settle(
                WebSocketError("timed out waiting for the subscribe ack (not retried)")
            ):
                logger.warning("Trading WebSocket subscribe ack timed out (not retried)")
            outcome = waiter.outcome  # set: either the ack/close, or the timeout just above
            if isinstance(outcome, BaseException):
                raise outcome
            assert outcome is not None
            return outcome
        finally:
            if self._ack_waiter is waiter:
                self._ack_waiter = None

    def _take_ack(self, frame: dict[str, Any]) -> bool:
        """Hand ``frame`` to the waiting subscribe if it is its ack; returns whether it was taken
        (an ack of another method or channel, or one that comes too late, is not)."""
        waiter = self._ack_waiter
        if waiter is None or waiter.done or not _ack_matches(frame, waiter.method, waiter.channel):
            return False
        try:
            waiter.settle(_ack_outcome(frame))
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("Trading WebSocket subscribe ack could not be read")
            waiter.settle(WebSocketError("the subscribe ack could not be read"))
        return True

    def unsubscribe(self, channel: str, topics: list[str]) -> None:
        """Remove topics subscribed with :meth:`subscribe`."""
        self._send_frame({"method": "UNSUBSCRIBE", "channel": channel, "topics": list(topics)})

    def ping(self) -> None:
        """Send ``PING_PONG``; the ack arrives on ``on_event``."""
        self._send_frame({"method": "PING_PONG"})

    def _send_frame(self, frame: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise WebSocketError("not connected")
        try:
            with self._send_lock:
                ws.send(json.dumps(frame))
        except Exception as exc:
            raise WebSocketError(f"failed to send: {type(exc).__name__}") from exc

    def forget(self, waiting: thread_queue.Queue) -> None:
        """Stop routing frames to ``waiting``; later frames with that id go to ``on_event``."""
        with self._lock:
            for key, value in list(self._pending.items()):
                if value is waiting:
                    del self._pending[key]

    @contextlib.contextmanager
    def stream(self, method: str, params: dict[str, Any]) -> Iterator[thread_queue.Queue]:
        """Send a command and yield its queue; the queue is released on exit."""
        waiting = self.request_stream(method, params)
        try:
            yield waiting
        finally:
            self.forget(waiting)

    def next_response(
        self, waiting: thread_queue.Queue, timeout_ms: float | None = None
    ) -> TradingWSResponse:
        """Take the next frame from a command queue.

        Raises:
            TradingWSError: For an error frame.
            WebSocketError: On timeout (the command is NOT retried) or a closed connection.
        """
        try:
            frame = waiting.get(timeout=timeout_ms / 1000 if timeout_ms else self._timeout)
        except thread_queue.Empty as exc:
            raise WebSocketError("timed out waiting for a response (not retried)") from exc
        if isinstance(frame, TradingWSError):
            raise frame
        if frame is None:
            raise WebSocketError(_closed_message(self._last_close_info))
        response = TradingWSResponse.from_frame(unwrap(frame, self._encoding))
        self._note_rate_limit(response.rate_limit)
        return response

    def _note_rate_limit(self, rate_limit: dict[str, Any]) -> None:
        """Remember the quota; at ``remaining == 0`` hold the next command until the reset."""
        if not rate_limit:
            return
        self.rate_limit = rate_limit
        if rate_limit.get("remaining") == 0:
            reset = min(float(rate_limit.get("resetMs") or 0) / 1000, self._max_rate_wait)
            self._blocked_until = self._clock() + reset

    def request(self, method: str, params: dict[str, Any]) -> TradingWSResponse:
        """Send one command and return its **first** response frame (the ack).

        Never retried: the frame is sent exactly once. A refused signature
        (401006/401008/401013) raises :class:`TradingWSError` with the server's code at once;
        the command is not re-sent in any encoding.
        """
        with self.stream(method, params) as waiting:
            return self.next_response(waiting)

    def _read_loop(self) -> None:
        ws = self._ws
        info: CloseInfo | None = None  # set only when the socket ended (not when we close it)
        try:
            while ws is not None and not self._closing:
                raw, closed = _recv_text(ws)
                if closed is not None:  # the peer's close frame: (code, reason)
                    info = make_close_info(*closed)
                    break
                frame = _decode(raw)
                if frame is None:
                    continue
                if is_rejection(frame):
                    self._rejection = rejection_error(frame)
                    self._fail_pending(self._rejection)
                    continue
                if self._take_ack(frame):
                    continue
                request_id = frame.get("id")
                with self._lock:
                    waiting = self._pending.get(request_id) if isinstance(request_id, str) else None
                if waiting is not None:
                    waiting.put(frame)
                elif self.on_event is not None:
                    try:
                        self.on_event(frame)
                    except Exception:  # pylint: disable=broad-exception-caught
                        logger.exception("Error in the on_event handler")
        except Exception:  # pylint: disable=broad-exception-caught
            if not self._closing:  # a close() we asked for is not worth a traceback
                logger.debug("Trading WebSocket reader ended", exc_info=True)
            info = make_close_info(None)  # the socket broke without a close frame: 1006
        finally:
            self._reader_ended(info)

    def _reader_ended(self, info: CloseInfo | None) -> None:
        """Wake the waiting commands and, for a close the server or network caused, record it,
        log it and call ``on_close`` once (no lock held). ``close()`` sets ``_closing`` first, so
        a close we start (or its late echo) never reaches the callback."""
        self._reader_gone = True  # before the wake-up: a subscribe that arrives later sees it
        if info is not None and not self._closing:
            self._last_close_info = info  # before waking the waiters: their error carries it
        else:
            info = None
        self._fail_pending()
        if info is not None:
            log_close(logger, "Trading WebSocket", info)
            notify_close(self.on_close, info, logger)
