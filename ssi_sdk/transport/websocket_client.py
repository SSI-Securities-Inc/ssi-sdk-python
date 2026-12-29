"""WebSocket client for SSI Streaming."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import random
import re
import socket
import struct
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

import websocket as ws_sync
import websockets
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as ws_async_connect

from ssi_sdk.config import Config
from ssi_sdk.constant import (
    AUTH_SCHEME_BEARER,
    CONTENT_TYPE_JSON,
    HEADER_ACCEPT,
    HEADER_AUTHORIZATION,
    HEADER_CONTENT_TYPE,
    WS_IDLE_TIMEOUT_MS,
    WS_PING_INTERVAL_MS,
    WS_ROUTE_ERROR,
    WS_THREAD_JOIN_TIMEOUT_MS,
    WS_THREAD_NAME,
)
from ssi_sdk.exceptions import AuthenticationError, ForbiddenError, WebSocketError
from ssi_sdk.transport.close_info import (
    CloseInfo,
    close_args_of_frame,
    close_info_of,
    log_close,
    make_close_info,
    notify_close,
)
from ssi_sdk.transport.dispatch import (
    ack_error_category,
    ack_partial_rejection,
    decode_message,
    routes_of,
    split_request,
)
from ssi_sdk.transport.reconnect import (
    ConnectionEvent,
    RejectionKind,
    SubscriptionBook,
    backoff_delay,
    classify_rejection,
    next_refresh_wait,
    rate_limit_wait,
    refresh_gap_wait,
)
from ssi_sdk.utils.redact import mask_bearer, safe_url

logger = logging.getLogger("ssi_sdk.transport.websocket")

MessageHandler = Callable[[dict[str, Any]], Any]
TokenProvider = Callable[[bool], "str | None | Awaitable[str | None]"]

# A connection that lasted at least this long counts as healthy: the backoff starts over.
_STABLE_SECONDS = 10.0
# Sync keepalive: longest wait for the send lock before a ping is skipped.
_PING_LOCK_TIMEOUT_SECONDS = 1.0
# Sync keepalive, after the silence limit: longest wait to send the close frame, and the pause
# before shutdown() and again before close() of the dead socket.
_CLOSE_SEND_TIMEOUT_SECONDS = 1.0
_ABORT_GRACE_SECONDS = 0.1


def _handshake_status(error: BaseException) -> int | None:
    """HTTP status of a failed WebSocket handshake, across websockets versions."""
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None) or getattr(error, "status_code", None)
    if status is None:
        match = re.search(r"HTTP (\d{3})|status (\d{3})", str(error))
        if match:
            status = int(match.group(1) or match.group(2))
    return int(status) if status is not None else None


def _log_handler_error(route: str, error: Exception) -> None:
    """Log a failing user handler without echoing its message unmasked; traceback at DEBUG."""
    logger.error(
        "Error in handler for route '%s': %s: %s",
        route,
        type(error).__name__,
        mask_bearer(str(error)),
    )
    logger.debug("Handler traceback", exc_info=True)


def _log_ack_error(message: dict[str, Any]) -> None:
    """Warn when the server refuses a subscribe/unsubscribe (e.g. ``order.*`` on an account the
    token does not own), so the refusal is not silent. Only the category is logged.

    An ack with status ``ok`` that still refused part of the request (invalid, denied or over the
    subscription limit) gets one warning with the categories and counts only. No topic names and
    no server text are logged: ``order``/``portfolio`` topics can carry an account number."""
    category = ack_error_category(message)
    if category is not None:
        logger.warning(
            "Server refused a %s request on %s: %s",
            message.get("method") or "?",
            message.get("channel") or "?",
            category,
        )
        return
    summary = ack_partial_rejection(message)
    if summary is not None:
        logger.warning(
            "Server partly refused a %s request on %s: %s",
            message.get("method") or "?",
            message.get("channel") or "?",
            summary,
        )


def _require_wss(url: str) -> None:
    """Refuse to open a socket that is not TLS-protected: the bearer token travels in it."""
    if urlparse(url).scheme.lower() != "wss":
        raise WebSocketError(f"streaming_url must use wss://, got {safe_url(url)!r}")


def _rejection_status(rejection: dict[str, Any] | None) -> int:
    """401, or 403 when the server's post-upgrade refusal frame says ``code: 403``."""
    try:
        return 403 if int((rejection or {}).get("code") or 0) == 403 else 401
    except (TypeError, ValueError):
        return 401


def _auth_error(status: int) -> AuthenticationError:
    """Error for credentials the server keeps rejecting even after a token refresh.

    A 403 (missing scope) is a ``ForbiddenError``, a subclass of ``AuthenticationError``.
    """
    cls = ForbiddenError if status == 403 else AuthenticationError
    return cls(
        f"WebSocket authentication failed after refreshing the token ({status})",
        code=str(status),
        status_code=status,
    )


class _SyncKeepalive:
    """Keepalive of ONE sync socket: ping on a clock, drop the socket only when it goes silent.

    A ping is sent every ``interval`` seconds after the socket opened, whether or not the pong of
    the previous one is back: a late or missing pong alone never ends the socket. The socket ends
    (close frame 1011, then the OS socket is shut down and closed, so the supervisor reconnects)
    only after ``idle`` seconds without any frame from the server: data, pong or ping. While the
    socket's thread is inside a user callback (:meth:`in_callback`) nothing is read, so that time
    is not silence: the count starts again when the callback returns. ``websocket-client``'s own
    ping is not used.

    It only ever touches the socket it was built for, never the one of a later reconnect.
    """

    def __init__(self, app: Any, core: Any, interval: float, idle: float):
        self.app = app
        self.timed_out = False  # True: this keepalive ended the socket
        self._core = core  # websocket.WebSocket
        self._raw = core.sock  # socket.socket or ssl.SSLSocket
        self._interval = interval
        self._idle = idle
        self._last_frame = time.monotonic()
        self._busy = False  # True: the socket's thread is inside a user callback
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="ssi-ws-keepalive", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """The socket is ending: no more pings, and no timeout can be declared after this."""
        with self._lock:
            self._stopped.set()

    def join(self) -> None:
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=WS_THREAD_JOIN_TIMEOUT_MS / 1000)

    def on_frame(self, _app: Any = None, _data: Any = None) -> None:
        """A ping or pong arrived (runs on the socket's thread): the link is alive."""
        self._last_frame = time.monotonic()

    @contextlib.contextmanager
    def in_callback(self):
        """Around work on the socket's thread that runs user callbacks (a data frame included)."""
        with self._lock:
            self._busy = True
        try:
            yield
        finally:
            with self._lock:
                self._last_frame = time.monotonic()
                self._busy = False

    def close_socket(self) -> None:
        """Close the OS socket (on Windows only this wakes a blocked ``select``/``recv``)."""
        try:
            self._raw.close()
        except OSError:
            logger.debug("Error while closing the socket", exc_info=True)

    def _idle_left(self) -> float:
        """Seconds of silence still allowed (the full limit while a callback runs)."""
        with self._lock:
            if self._busy:
                return self._idle
            return self._last_frame + self._idle - time.monotonic()

    def _run(self) -> None:
        next_ping = time.monotonic() + self._interval
        while True:
            wait = min(next_ping - time.monotonic(), self._idle_left())
            if self._stopped.wait(max(0.0, wait)):
                return
            if self._idle_left() <= 0:
                self._abort(ws_sync.WebSocketTimeoutException("no frame received"))
                if self.timed_out or not self._core.connected or not self.app.keep_running:
                    return  # ended here, or already ending
                continue  # a frame or a callback got in first
            if time.monotonic() >= next_ping:
                next_ping = max(next_ping + self._interval, time.monotonic())
                self._ping()

    def _ping(self) -> None:
        """One ping; a failure is not a verdict (silence is), and it must not block the watch."""
        # another sender stuck on a dead link holds this lock: skip rather than hang behind it
        if not self._core.lock.acquire(timeout=_PING_LOCK_TIMEOUT_SECONDS):
            return
        self._core.lock.release()
        try:
            self._core.ping(os.urandom(4))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.debug("Could not send a ping: %s", type(exc).__name__)

    def _abort(self, error: Exception) -> None:
        with self._lock:
            # already ending (close frame, disconnect(), token cycle): not ours to report
            if self._stopped.is_set() or not self._core.connected or not self.app.keep_running:
                return
            # checked again under the lock: a frame or a callback may have just got in
            if self._busy or time.monotonic() - self._last_frame < self._idle:
                return
            self.timed_out = True
        logger.error("WebSocket error: %s", type(error).__name__)
        self._core.connected = False  # no close handshake on a dead link
        self.app.keep_running = False  # the reader must not answer the peer's close echo
        self._send_close_frame()
        time.sleep(_ABORT_GRACE_SECONDS)  # let a live peer read it before a possible TCP reset
        try:
            # The base method: SSLSocket.shutdown() would drop the TLS state under the reader.
            socket.socket.shutdown(self._raw, socket.SHUT_RDWR)  # wakes the reader (not Windows)
        except (OSError, TypeError):
            logger.debug("Error while shutting down the socket", exc_info=True)
        time.sleep(_ABORT_GRACE_SECONDS)
        self.close_socket()

    def _send_close_frame(self) -> None:
        """Best effort and bounded: close code 1011, as on the async client's ping timeout."""
        frame = ws_sync.ABNF.create_frame(
            struct.pack("!H", 1011) + b"idle timeout", ws_sync.ABNF.OPCODE_CLOSE
        )
        try:
            if self._core.lock.acquire(timeout=_CLOSE_SEND_TIMEOUT_SECONDS):
                try:
                    self._raw.settimeout(_CLOSE_SEND_TIMEOUT_SECONDS)
                    self._raw.sendall(frame.format())
                finally:
                    self._core.lock.release()
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Could not send the close frame", exc_info=True)


class AsyncWebSocketClient:
    """Async WebSocket client for SSI real-time streaming.

    ``connect()`` starts a supervisor task that keeps one socket open: it re-opens the socket
    after a drop (exponential backoff with jitter, capped), always with a fresh token from
    ``token_provider``, re-opens it ahead of the token's expiry (the server never closes a
    socket whose JWT expired, it only checks at connect), and re-sends every subscription.
    The old socket is always closed before a new one opens: the server allows only 10 per
    client and a leak would exhaust that quota.
    """

    def __init__(
        self,
        config: Config,
        *,
        token_provider: TokenProvider | None = None,
        expiry_provider: Callable[[], float | int] | None = None,
        auto_reconnect: bool | None = None,
        connect_fn: Callable[..., Awaitable[Any]] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        random_fn: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        """Initialize the async WebSocket client.

        Args:
            config: SDK configuration (``streaming_url``, ``proxy``, ``max_retries`` ...).
            token_provider: ``provider(force_refresh) -> token`` (sync or async), called before
                every connect. ``force_refresh`` is True after the server rejected the token
                and when cycling for expiry. Without it the token from ``set_token`` is used.
            expiry_provider: Returns the epoch second when the credentials stop working (the
                earlier of access and refresh token); 0 means unknown.
            auto_reconnect: Re-open the socket after a drop. Defaults to
                ``config.auto_reconnect``.
            connect_fn: Coroutine factory used to open a socket (tests inject a fake).
            sleep_fn: Awaitable sleep (tests inject a fake clock).
            random_fn: Uniform random in [0, 1) used for jitter.
            clock: Wall clock in epoch seconds. When given it also times the shortest gap
                between two proactive token refreshes (``time.monotonic`` otherwise).
        """
        self._config = config
        self._connection: ClientConnection | None = None
        self._handlers: dict[str, list[MessageHandler]] = {}
        self._supervisor: asyncio.Task[None] | None = None
        self._token: str | None = None
        self._token_provider = token_provider
        self._expiry_provider = expiry_provider
        self._auto_reconnect = config.auto_reconnect if auto_reconnect is None else auto_reconnect
        self._connect_fn = connect_fn or ws_async_connect
        self._sleep = sleep_fn or asyncio.sleep
        self._random = random_fn or random.random
        self._clock = clock or time.time
        # Monotonic time of the last proactive token refresh (None: none since connect()).
        self._monotonic = clock or time.monotonic
        self._last_proactive_refresh: float | None = None
        self._closing = False
        self._subscriptions = SubscriptionBook()
        self._rejection: dict[str, Any] | None = None
        self._rejected = asyncio.Event()
        self._last_error: Exception | None = None
        self._reconnect_count = 0
        self._last_close_info: CloseInfo | None = None
        self.on_state: Callable[[ConnectionEvent], Any] | None = None
        self.on_close: Callable[[CloseInfo], Any] | None = None
        self._headers: dict = {
            HEADER_CONTENT_TYPE: CONTENT_TYPE_JSON,
            HEADER_ACCEPT: CONTENT_TYPE_JSON,
        }

    def set_token(self, token: str) -> None:
        """Set a static authentication token (used when no ``token_provider`` is given).

        Args:
            token: The bearer token used to authenticate the connection.
        """
        self._token = token

    @property
    def last_error(self) -> Exception | None:
        """The error that ended the supervisor (a connection that could not be recovered)."""
        return self._last_error

    @property
    def reconnect_count(self) -> int:
        """How many times the socket was re-opened after the first connect."""
        return self._reconnect_count

    @property
    def last_close_info(self) -> CloseInfo | None:
        """Close code + reason of the last close the server (or the network) caused.

        ``None`` before the first one; cleared by ``connect()``, kept across auto-reconnects.
        A close you start yourself (``disconnect()``, token refresh) is not recorded.
        """
        return self._last_close_info

    def _emit(self, state: str, error: Exception | None = None) -> None:
        """Tell ``on_state`` (if set) about a connection change; its errors never propagate."""
        handler = self.on_state
        if handler is None:
            return
        try:
            result = handler(ConnectionEvent(state, self._reconnect_count, error))
            if inspect.isawaitable(result):
                asyncio.ensure_future(result)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Error in the on_state handler")

    def _note_close(self, info: CloseInfo) -> None:
        """Record a server-side close, log it and call ``on_close`` once (never raises)."""
        self._last_close_info = info
        log_close(logger, "WebSocket", info)
        notify_close(self.on_close, info, logger, schedule=True)

    async def connect(self) -> None:
        """Open the WebSocket and keep it open.

        Returns once the first connection is established; later drops are handled in the
        background (see the class docstring).

        Raises:
            WebSocketError: If ``streaming_url`` is not ``wss://``, or the first connection
                fails after ``config.max_retries`` attempts.
            AuthenticationError: If the server keeps rejecting the credentials, or they cannot
                be renewed without a new OTP (``ReauthenticationRequired``).
        """
        if self._supervisor is not None and not self._supervisor.done():
            return
        _require_wss(self._config.streaming_url)
        self._closing = False
        self._last_error = None
        self._last_close_info = None
        self._last_proactive_refresh = None  # the first proactive refresh is never held
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._supervisor = asyncio.create_task(self._supervise(ready))
        try:
            await ready
        except BaseException:
            await self.disconnect()
            raise

    async def disconnect(self) -> None:
        """Stop the supervisor, close the socket and forget the subscriptions."""
        self._closing = True
        task, self._supervisor = self._supervisor, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # pylint: disable=broad-exception-caught
                pass
        await self._close_connection()
        self._subscriptions.clear()
        logger.info("WebSocket disconnected")

    def on(self, channel: str, handler: MessageHandler | None) -> None:
        """Register a handler for a specific channel/message type.

        Passing ``None`` clears all handlers for the channel (equivalent to
        calling ``off(channel)``).

        Args:
            channel: The channel name to subscribe to.
            handler: Callback function invoked with the message data, or
                ``None`` to clear the channel's handlers.
        """
        if handler is None:
            self._handlers.pop(channel, None)
            return
        self._handlers[channel] = [handler]

    def off(self, channel: str, handler: MessageHandler | None = None) -> None:
        """Unregister handler(s) for a channel.

        Args:
            channel: The channel name.
            handler: Specific handler to remove, or None to remove all.
        """
        if channel not in self._handlers:
            return
        if handler is None:
            del self._handlers[channel]
        else:
            self._handlers[channel] = [h for h in self._handlers[channel] if h is not handler]

    async def send(self, data: dict[str, Any]) -> None:
        """Send a message through the WebSocket.

        A successful subscribe/unsubscribe is remembered so it is re-sent after a reconnect.

        Args:
            data: The message payload to serialize as JSON and send.
        Raises:
            WebSocketError: If not connected or if sending the message fails.
        """
        connection = self._connection
        if not connection:
            raise WebSocketError("Not connected. Call connect() first.")
        try:
            for part in split_request(data):
                await connection.send(json.dumps(part))
        except Exception as e:
            raise WebSocketError(f"Failed to send message: {e}") from e
        self._subscriptions.record(data)

    # ── supervisor ───────────────────────────────────────────

    async def _current_token(self, force_refresh: bool) -> str | None:
        """Get the token for the next connect (never logged)."""
        if self._token_provider is None:
            return self._token
        result = self._token_provider(force_refresh)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def _open(self, force_refresh: bool) -> Any:
        """Open one socket with a freshly obtained token."""
        token = await self._current_token(force_refresh)
        headers = dict(self._headers)
        if token:
            headers[HEADER_AUTHORIZATION] = f"{AUTH_SCHEME_BEARER}{token}"
        kwargs: dict[str, Any] = {"additional_headers": headers}
        if self._config.proxy:
            kwargs["proxy"] = self._config.proxy
        url = self._config.streaming_url
        logger.debug("Connecting to WebSocket %s", safe_url(url))
        connection = await self._connect_fn(url, **kwargs)
        self._connection = connection
        self._rejection = None
        self._rejected.clear()
        logger.info("WebSocket connected to %s", safe_url(url))
        return connection

    async def _close_connection(self) -> None:
        """Close the current socket, if any. Always called before another one is opened."""
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                await connection.close()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Error while closing the WebSocket", exc_info=True)

    async def _resubscribe(self, connection: Any) -> None:
        """Re-send every remembered subscription on a new socket."""
        for request in self._subscriptions.requests():
            for part in split_request(request):
                await connection.send(json.dumps(part))

    async def _serve(self, connection: Any) -> str:
        """Run one socket until it closes, the server rejects it, or it must be cycled.

        Returns:
            ``"closed"``, ``"rejected"`` or ``"refresh"``.
        """
        listen = asyncio.create_task(self._listen(connection))
        rejected = asyncio.create_task(self._rejected.wait())
        waiting: dict[asyncio.Task, str] = {listen: "closed", rejected: "rejected"}
        plan = self._refresh_plan()
        if plan is not None:
            waiting[asyncio.create_task(self._wait_for_refresh(plan))] = "refresh"
        try:
            done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            reason = next(waiting[task] for task in waiting if task in done)
            # A refusal frame is followed by a close; report the cause, not the symptom.
            return "rejected" if reason == "closed" and self._rejection else reason
        finally:
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)

    def _refresh_plan(self) -> tuple[float, bool] | None:
        """``next_refresh_wait`` for the current expiry and clock (None: no proactive refresh)."""
        return next_refresh_wait(
            self._expiry_provider() if self._expiry_provider else 0, self._clock()
        )

    async def _wait_for_refresh(self, plan: tuple[float, bool]) -> None:
        """Return when the socket should be cycled for a fresh token.

        Each sleep is at most ``WS_TOKEN_REFRESH_MAX_WAIT_MS`` (24 h). When the refresh is
        further away it sleeps 24 h, then reads the expiry and the clock again and computes the
        rest (no reconnect, no new token). If the expiry has become unknown by then it waits
        until the socket ends (no proactive refresh, as for an unknown expiry at connect). A
        refresh up to 24 h away is one sleep, exactly as before. When the previous proactive
        refresh was less than ``WS_TOKEN_REFRESH_MIN_INTERVAL_MS`` ago, a due refresh waits
        for the rest of that interval first (``refresh_gap_wait``), so an expiry that stays
        past after a refresh cannot make a tight refresh + reconnect loop.
        """
        seconds, due = plan
        while True:
            await self._sleep(seconds)
            if due:
                break
            again = self._refresh_plan()
            if again is None:
                await asyncio.get_running_loop().create_future()  # until cancelled by _serve
                return
            seconds, due = again
        gap = refresh_gap_wait(self._last_proactive_refresh, self._monotonic())
        if gap > 0:
            logger.debug("Proactive token refresh held %.1fs (minimum interval)", gap)
            await self._sleep(gap)  # cancelled with the socket (disconnect() included)

    def _fail(self, error: Exception, ready: asyncio.Future[None] | None) -> None:
        """Record a fatal error and, if the first connect is still pending, raise it there."""
        self._last_error = error
        logger.error("WebSocket stopped: %s", type(error).__name__)
        self._emit("failed", error)
        if ready is not None and not ready.done():
            ready.set_exception(error)

    async def _supervise(self, ready: asyncio.Future[None]) -> None:
        """Keep one socket open until ``disconnect()`` (see the class docstring)."""
        pending: asyncio.Future[None] | None = ready
        attempt = 0
        auth_retried = False
        force_refresh = False
        proactive = False  # the next connect is a proactive token refresh
        try:
            while not self._closing:
                try:
                    connection = await self._open(force_refresh)
                except asyncio.CancelledError:
                    raise
                except AuthenticationError as exc:
                    self._fail(exc, pending)  # cannot be fixed by retrying: needs a new OTP
                    return
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    status = _handshake_status(exc)
                    if status in (401, 403):
                        if auth_retried:
                            self._fail(_auth_error(status), pending)
                            return
                        auth_retried, force_refresh = True, True
                        continue
                    wait = rate_limit_wait(None) if status == 429 else self._backoff(attempt)
                    attempt += 1
                    if pending is not None and attempt >= max(1, self._config.max_retries):
                        self._fail(
                            WebSocketError(
                                f"Failed to connect to {safe_url(self._config.streaming_url)} "
                                f"after {attempt} attempts: {type(exc).__name__}"
                            ),
                            pending,
                        )
                        return
                    logger.warning(
                        "WebSocket connect attempt %d failed (%s); retrying in %.1fs",
                        attempt,
                        type(exc).__name__,
                        wait,
                    )
                    await self._sleep(wait)
                    continue
                finally:
                    if proactive:  # the new token was asked for: the gap counts from here
                        self._last_proactive_refresh = self._monotonic()
                        proactive = False

                opened_at = self._clock()
                force_refresh = False
                try:
                    await self._resubscribe(connection)
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.warning("Could not restore subscriptions", exc_info=True)
                if pending is not None:
                    pending.set_result(None)
                    pending = None
                    self._emit("connected")
                else:
                    self._reconnect_count += 1
                    logger.info("WebSocket reconnected (#%d)", self._reconnect_count)
                    self._emit("reconnected")

                reason = await self._serve(connection)
                # Only a close the server (or the network) caused counts: a socket we cycle for
                # the token or drop after a refusal frame ("refresh"/"rejected") does not.
                info = close_info_of(connection) if reason == "closed" else None
                await self._close_connection()
                if self._closing:
                    return  # disconnect() won: a late close frame (echo) must not reach on_close
                if info is not None:
                    self._note_close(info)
                self._emit("disconnected")
                stable = self._clock() - opened_at > _STABLE_SECONDS
                attempt = 0 if stable else attempt + 1

                if reason == "refresh":
                    force_refresh = True  # the old token is about to expire: get a new one
                    proactive = True
                    continue
                if reason == "rejected":
                    kind, retry_after = classify_rejection(self._rejection or {})
                    if kind is RejectionKind.AUTH:
                        if auth_retried:
                            self._fail(_auth_error(_rejection_status(self._rejection)), None)
                            return
                        auth_retried, force_refresh = True, True
                        continue
                    wait = (
                        rate_limit_wait(retry_after)
                        if kind is RejectionKind.RATE_LIMITED
                        else self._backoff(attempt)
                    )
                else:
                    auth_retried = False
                    if not self._auto_reconnect:
                        return
                    wait = self._backoff(attempt)
                logger.info("WebSocket closed; reconnecting in %.1fs", wait)
                await self._sleep(wait)
        finally:
            await self._close_connection()
            if pending is not None and not pending.done():
                pending.cancel()

    def _backoff(self, attempt: int) -> float:
        """Delay before reconnect attempt number ``attempt`` (exponential, jittered, capped)."""
        return backoff_delay(
            attempt, float(self._config.retry_delay_ms) / 1000, jitter=self._random()
        )

    # ── receive ──────────────────────────────────────────────

    async def _listen(self, connection: Any) -> None:
        """Receive frames from one socket and dispatch them until it closes."""
        try:
            async for raw_message in connection:
                message = decode_message(raw_message)
                if message is None:
                    continue
                if WS_ROUTE_ERROR in routes_of(message):
                    self._rejection = message
                    self._rejected.set()
                await self._dispatch(message)
        except websockets.exceptions.ConnectionClosed:
            logger.debug("WebSocket connection closed")  # code + reason: see _note_close
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("WebSocket listen error")

    async def _dispatch(self, message: dict[str, Any]) -> None:
        """Hand a decoded frame to every handler on its routes.

        A handler that raises is logged and skipped: it must not end the listen loop.
        """
        _log_ack_error(message)
        for route in routes_of(message):
            for handler in list(self._handlers.get(route, [])):
                try:
                    result = handler(message)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as e:  # pylint: disable=broad-exception-caught
                    _log_handler_error(route, e)

    async def wait(self, timeout_ms: float | None = None) -> None:
        """Block until the supervisor ends (disconnect or unrecoverable error) or timeout.

        Args:
            timeout_ms: Maximum milliseconds to wait, or None to wait indefinitely.
        """
        task = self._supervisor
        if task is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(task),
                timeout=None if timeout_ms is None else timeout_ms / 1000,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    @property
    def is_connected(self) -> bool:
        """Whether a socket is currently open.

        Returns:
            True if the connection is open and the supervisor is running.
        """
        return (
            self._connection is not None
            and self._supervisor is not None
            and not self._supervisor.done()
        )


class WebSocketClient:
    """Synchronous WebSocket client for SSI real-time streaming.

    Uses ``websocket-client`` (sync). ``connect()`` starts a supervisor thread that keeps one
    socket open with the same policy as :class:`AsyncWebSocketClient`: reconnect with capped,
    jittered backoff and a fresh token (``token_provider`` is called from that background
    thread), cycle the socket ahead of token expiry, honour the server's refusal frames, and
    re-send every subscription. The old socket is always closed before a new one opens.

    Each open socket has its own keepalive thread (:class:`_SyncKeepalive`): it pings every 20 s
    and drops the socket only after 60 s without any frame from the server (time spent inside
    your callbacks does not count). Unlike the async client, a late pong alone never drops it.
    """

    def __init__(
        self,
        config: Config,
        *,
        token_provider: Callable[[bool], str | None] | None = None,
        expiry_provider: Callable[[], float | int] | None = None,
        auto_reconnect: bool | None = None,
        app_factory: Callable[..., Any] | None = None,
        random_fn: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        """Initialize the sync WebSocket client.

        Args:
            config: SDK configuration (``streaming_url``, ``proxy``, ``timeout_ms`` ...).
            token_provider: ``provider(force_refresh) -> token``, called before every connect.
                ``force_refresh`` is True after the server rejected the token and when cycling
                for expiry. Without it the token from ``set_token`` is used.
            expiry_provider: Returns the epoch second when the credentials stop working (the
                earlier of access and refresh token); 0 means unknown.
            auto_reconnect: Re-open the socket after a drop. Defaults to
                ``config.auto_reconnect``.
            app_factory: Builds the socket app (``WebSocketApp`` by default; tests inject one).
            random_fn: Uniform random in [0, 1) used for jitter.
            clock: Wall clock in epoch seconds. When given it also times the shortest gap
                between two proactive token refreshes (``time.monotonic`` otherwise).
        """
        self._config = config
        self._handlers: dict[str, list[MessageHandler]] = {}
        self._token: str | None = None
        self._token_provider = token_provider
        self._expiry_provider = expiry_provider
        self._auto_reconnect = config.auto_reconnect if auto_reconnect is None else auto_reconnect
        self._app_factory = app_factory or ws_sync.WebSocketApp
        self._random = random_fn or random.random
        self._clock = clock or time.time
        # Monotonic time of the last proactive token refresh (None: none since connect()).
        self._monotonic = clock or time.monotonic
        self._last_proactive_refresh: float | None = None
        self._ws: Any = None
        self._supervisor: threading.Thread | None = None
        self._closing = threading.Event()
        self._opened = threading.Event()
        self._open_seen = False
        self._ready = threading.Event()
        self._ready_error: Exception | None = None
        self._send_lock = threading.Lock()
        self._subscriptions = SubscriptionBook()
        self._rejection: dict[str, Any] | None = None
        self._handshake_status: int | None = None
        self._cycle = False
        self._first_connect = True
        self._last_error: Exception | None = None
        self._reconnect_count = 0
        self._last_close_info: CloseInfo | None = None
        self._close_args: tuple[Any, Any] | None = None  # what the socket's on_close reported
        self._keepalive: _SyncKeepalive | None = None  # of the socket that is open now
        self.on_state: Callable[[ConnectionEvent], Any] | None = None
        self.on_close: Callable[[CloseInfo], Any] | None = None
        self._headers: dict = {
            HEADER_CONTENT_TYPE: CONTENT_TYPE_JSON,
            HEADER_ACCEPT: CONTENT_TYPE_JSON,
        }

    def set_token(self, token: str) -> None:
        """Set a static authentication token (used when no ``token_provider`` is given).

        Args:
            token: The bearer token used to authenticate the connection.
        """
        self._token = token

    @property
    def last_error(self) -> Exception | None:
        """The error that ended the supervisor (a connection that could not be recovered)."""
        return self._last_error

    @property
    def reconnect_count(self) -> int:
        """How many times the socket was re-opened after the first connect."""
        return self._reconnect_count

    @property
    def last_close_info(self) -> CloseInfo | None:
        """Close code + reason of the last close the server (or the network) caused.

        ``None`` before the first one; cleared by ``connect()``, kept across auto-reconnects.
        A close you start yourself (``disconnect()``, token refresh) is not recorded. Safe to
        read from any thread: the value is immutable and replaced in one assignment.
        """
        return self._last_close_info

    def _emit(self, state: str, error: Exception | None = None) -> None:
        """Tell ``on_state`` (if set) about a connection change; its errors never propagate.

        It runs on the SDK's own thread, so keep the handler short.
        """
        handler = self.on_state
        if handler is None:
            return
        try:
            handler(ConnectionEvent(state, self._reconnect_count, error))
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Error in the on_state handler")

    def _note_close(self) -> None:
        """After a socket that was open ended: if the server (or the network) ended it, record
        the close, log it and call ``on_close`` once; never raises, no lock held.

        ``websocket-client`` also runs its ``on_close`` when *we* close (``disconnect()``, the
        token cycle, our reply to a refusal frame), so the decision is made here, from our own
        flags, just before the call. A late close frame after ``disconnect()`` is ignored.
        """
        args, self._close_args = self._close_args, None
        if self._closing.is_set() or self._cycle or self._rejection is not None:
            return
        code, reason = args if args is not None else (None, None)  # None: no close frame seen
        info = make_close_info(code, reason)
        self._last_close_info = info
        log_close(logger, "WebSocket", info)
        notify_close(self.on_close, info, logger)

    def connect(self) -> None:
        """Open the WebSocket and keep it open.

        Returns once the first connection is established; later drops are handled by the
        background thread.

        Raises:
            WebSocketError: If the first connection fails after ``config.max_retries`` attempts
                or does not come up within ``config.timeout_ms`` milliseconds.
            AuthenticationError: If the server keeps rejecting the credentials, or they cannot
                be renewed without a new OTP (``ReauthenticationRequired``).
        """
        if self._supervisor is not None and self._supervisor.is_alive():
            return
        _require_wss(self._config.streaming_url)
        self._closing.clear()
        self._ready.clear()
        self._ready_error = None
        self._last_error = None
        self._last_close_info = None
        self._last_proactive_refresh = None  # the first proactive refresh is never held
        self._supervisor = threading.Thread(
            target=self._supervise, daemon=True, name=WS_THREAD_NAME
        )
        self._supervisor.start()
        timeout = (self._config.timeout_ms or 30_000) / 1000
        if not self._ready.wait(timeout=timeout):
            self.disconnect()
            url = safe_url(self._config.streaming_url)
            raise WebSocketError(f"Timed out waiting for WebSocket connection to {url}")
        if self._ready_error is not None:
            error, self._ready_error = self._ready_error, None
            self.disconnect()
            raise error

    def disconnect(self) -> None:
        """Stop the supervisor, close the socket and forget the subscriptions."""
        self._closing.set()
        self._opened.clear()
        keepalive = self._keepalive
        if keepalive is not None:
            keepalive.stop()  # first: a slow close handshake must not count as silence
        app = self._ws
        if app is not None:
            try:
                app.close()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Error while closing the WebSocket", exc_info=True)
        thread = self._supervisor
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=WS_THREAD_JOIN_TIMEOUT_MS / 1000)
        if keepalive is not None:
            keepalive.join()
        self._ws = None
        self._supervisor = None
        self._subscriptions.clear()
        logger.info("WebSocket disconnected")

    def on(self, channel: str, handler: MessageHandler | None) -> None:
        """Register a handler for a specific channel/message type.

        Passing ``None`` clears all handlers for the channel (equivalent to
        calling ``off(channel)``).

        Args:
            channel: The channel name to subscribe to.
            handler: Callback function invoked with the message data, or
                ``None`` to clear the channel's handlers.
        """
        if handler is None:
            self._handlers.pop(channel, None)
            return
        self._handlers[channel] = [handler]

    def off(self, channel: str, handler: MessageHandler | None = None) -> None:
        """Unregister handler(s) for a channel.

        Args:
            channel: The channel name.
            handler: Specific handler to remove, or None to remove all.
        """
        if channel not in self._handlers:
            return
        if handler is None:
            del self._handlers[channel]
        else:
            self._handlers[channel] = [h for h in self._handlers[channel] if h is not handler]

    def send(self, data: dict[str, Any]) -> None:
        """Send a message through the WebSocket (safe to call from any thread).

        A successful subscribe/unsubscribe is remembered so it is re-sent after a reconnect.

        Args:
            data: The message payload to serialize as JSON and send.
        Raises:
            WebSocketError: If not connected or if sending the message fails.
        """
        app = self._ws
        if not app or self._closing.is_set() or not self._opened.is_set():
            raise WebSocketError("Not connected. Call connect() first.")
        try:
            with self._send_lock:
                for part in split_request(data):
                    app.send(json.dumps(part))
        except Exception as e:
            raise WebSocketError(f"Failed to send message: {e}") from e
        self._subscriptions.record(data)

    # ── supervisor ───────────────────────────────────────────

    def _backoff(self, attempt: int) -> float:
        """Delay before reconnect attempt number ``attempt`` (exponential, jittered, capped)."""
        return backoff_delay(
            attempt, float(self._config.retry_delay_ms) / 1000, jitter=self._random()
        )

    def _wait(self, seconds: float) -> None:
        """Sleep between connection attempts; ``disconnect()`` wakes it immediately."""
        self._closing.wait(seconds)

    def _fail(self, error: Exception, first: bool) -> None:
        """Record a fatal error and, if the first connect is still pending, raise it there."""
        self._last_error = error
        logger.error("WebSocket stopped: %s", type(error).__name__)
        self._emit("failed", error)
        if first:
            self._ready_error = error
            self._ready.set()

    def _run_forever_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``run_forever``: proxy settings only.

        No ``ping_interval`` / ``ping_timeout``: the SDK runs its own keepalive
        (:class:`_SyncKeepalive`).
        """
        kwargs: dict[str, Any] = {}
        if self._config.proxy:
            parsed = urlparse(self._config.proxy)
            kwargs["http_proxy_host"] = parsed.hostname
            kwargs["http_proxy_port"] = parsed.port
            if parsed.username:
                kwargs["http_proxy_auth"] = (parsed.username, parsed.password)
            if parsed.scheme.startswith("socks"):
                kwargs["proxy_type"] = parsed.scheme
        return kwargs

    def _supervise(self) -> None:
        """Keep one socket open until ``disconnect()`` (see the class docstring)."""
        first = True
        attempt = 0
        auth_retried = False
        force_refresh = False
        proactive = False  # the next token is a proactive refresh
        while not self._closing.is_set():
            # 1. a fresh token, obtained on this background thread
            try:
                token = (
                    self._token_provider(force_refresh)
                    if self._token_provider
                    else self._token
                )
            except AuthenticationError as exc:
                self._fail(exc, first)  # cannot be fixed by retrying: needs a new OTP
                return
            except Exception as exc:  # pylint: disable=broad-exception-caught
                token = None
                token_error: Exception | None = exc
            else:
                token_error = None
            finally:
                if proactive:  # the new token was asked for: the gap counts from here
                    self._last_proactive_refresh = self._monotonic()
                    proactive = False
            if self._closing.is_set():  # disconnect() while the token was being fetched
                return

            # 2. open one socket and serve it until it ends
            opened_at = self._clock()
            self._handshake_status = None
            self._rejection = None
            self._cycle = False
            self._open_seen = False
            self._close_args = None
            self._opened.clear()
            if token_error is None:
                self._serve_once(token, first)
            was_open = self._open_seen  # the socket came up at least once, then ended
            self._opened.clear()
            app, self._ws = self._ws, None
            if app is not None:  # the old socket is fully closed before another opens
                try:
                    app.close()
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.debug("Error while closing the WebSocket", exc_info=True)
            if self._closing.is_set():
                return
            force_refresh = False

            # 3. decide what happens next
            if not was_open:
                status = self._handshake_status
                if status in (401, 403):
                    if auth_retried:
                        self._fail(_auth_error(status), first)
                        return
                    auth_retried, force_refresh = True, True
                    continue
                wait = rate_limit_wait(None) if status == 429 else self._backoff(attempt)
                attempt += 1
                if first and attempt >= max(1, self._config.max_retries):
                    cause = type(token_error).__name__ if token_error else "handshake failed"
                    self._fail(
                        WebSocketError(
                            f"Failed to connect to {safe_url(self._config.streaming_url)} "
                            f"after {attempt} attempts: {cause}"
                        ),
                        first,
                    )
                    return
                logger.warning(
                    "WebSocket connect attempt %d failed; retrying in %.1fs", attempt, wait
                )
                self._wait(wait)
                continue

            first = False
            self._note_close()
            self._emit("disconnected")
            stable = self._clock() - opened_at > _STABLE_SECONDS
            attempt = 0 if stable else attempt + 1
            if self._cycle:
                force_refresh = True  # the old token is about to expire: get a new one
                proactive = True
                continue
            if self._rejection is not None:
                kind, retry_after = classify_rejection(self._rejection)
                if kind is RejectionKind.AUTH:
                    if auth_retried:
                        self._fail(_auth_error(_rejection_status(self._rejection)), False)
                        return
                    auth_retried, force_refresh = True, True
                    continue
                wait = (
                    rate_limit_wait(retry_after)
                    if kind is RejectionKind.RATE_LIMITED
                    else self._backoff(attempt)
                )
            else:
                auth_retried = False
                if not self._auto_reconnect:
                    return
                wait = self._backoff(attempt)
            logger.info("WebSocket closed; reconnecting in %.1fs", wait)
            self._wait(wait)

    def _serve_once(self, token: str | None, first: bool) -> None:
        """Open one socket and block until it closes."""
        headers = dict(self._headers)
        if token:
            headers[HEADER_AUTHORIZATION] = f"{AUTH_SCHEME_BEARER}{token}"
        url = self._config.streaming_url
        logger.debug("Connecting to WebSocket %s", safe_url(url))
        self._first_connect = first
        self._keepalive = None
        self._ws = self._app_factory(
            url,
            header=[f"{k}: {v}" for k, v in headers.items()],
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
            on_open=self._on_open,
        )
        stop = self._schedule_cycle()
        try:
            self._ws.run_forever(**self._run_forever_kwargs())
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("WebSocket run_forever ended with an error", exc_info=True)
        finally:
            if stop is not None:
                stop.set()
            self._end_keepalive()

    def _start_keepalive(self, app: Any) -> None:
        """Start the keepalive of the socket that just opened (an app without one is skipped)."""
        core = getattr(app, "sock", None)
        if getattr(core, "sock", None) is None or self._closing.is_set():
            return
        keepalive = _SyncKeepalive(
            app, core, WS_PING_INTERVAL_MS / 1000, WS_IDLE_TIMEOUT_MS / 1000
        )
        app.on_ping = keepalive.on_frame
        app.on_pong = keepalive.on_frame
        self._keepalive = keepalive
        keepalive.start()

    def _end_keepalive(self) -> None:
        """The socket ended: stop its keepalive thread before another socket is opened."""
        keepalive, self._keepalive = self._keepalive, None
        if keepalive is None:
            return
        keepalive.stop()
        keepalive.join()
        if keepalive.timed_out:
            keepalive.close_socket()  # the library skips it: the socket is marked disconnected

    def _refresh_plan(self) -> tuple[float, bool] | None:
        """``next_refresh_wait`` for the current expiry and clock (None: no proactive refresh)."""
        return next_refresh_wait(
            self._expiry_provider() if self._expiry_provider else 0, self._clock()
        )

    def _refresh_wait(self, stop: threading.Event, seconds: float) -> bool:
        """One wait of the refresh timer; True when ``stop`` was set (tests replace this)."""
        return stop.wait(seconds)

    def _schedule_cycle(self) -> threading.Event | None:
        """Plan the proactive reconnect that replaces the token before it expires.

        A daemon thread waits, at most ``WS_TOKEN_REFRESH_MAX_WAIT_MS`` (24 h) at a time, then
        closes the socket so the supervisor reconnects with a fresh token. When the refresh is
        further away it waits 24 h, then reads the expiry and the clock again and computes the
        rest (no reconnect, no new token); if the expiry has become unknown it stops (no
        proactive refresh for this socket). Every wait stays below ``threading.TIMEOUT_MAX``.
        A due refresh less than ``WS_TOKEN_REFRESH_MIN_INTERVAL_MS`` after the previous
        proactive one first waits for the rest of that interval (``refresh_gap_wait``); the
        socket ending (``disconnect()`` included) stops that wait too.

        Returns:
            The event that stops the thread (set it when the socket ends), or None when no
            expiry is known.
        """
        plan = self._refresh_plan()
        if plan is None:
            return None
        stop = threading.Event()

        def _run() -> None:
            seconds, due = plan
            while True:
                if self._refresh_wait(stop, seconds) or stop.is_set():
                    return  # the socket ended first
                if due:
                    break
                again = self._refresh_plan()
                if again is None:
                    return
                seconds, due = again
            gap = refresh_gap_wait(self._last_proactive_refresh, self._monotonic())
            if gap > 0:
                logger.debug("Proactive token refresh held %.1fs (minimum interval)", gap)
                if self._refresh_wait(stop, gap) or stop.is_set():
                    return  # the socket ended (or disconnect()) while holding
            self._cycle = True
            app = self._ws
            if app is not None:
                app.close()

        threading.Thread(target=_run, name="ssi-ws-token-refresh", daemon=True).start()
        return stop

    # ── callbacks (run on the socket's thread) ───────────────

    def _in_callback(self) -> contextlib.AbstractContextManager:
        """Marks time on the socket's thread that must not count as silence on the link."""
        keepalive = self._keepalive
        return contextlib.nullcontext() if keepalive is None else keepalive.in_callback()

    def _on_open(self, ws_app: Any) -> None:
        """Restore subscriptions, then signal that the socket is up."""
        for request in (part for r in self._subscriptions.requests() for part in split_request(r)):
            try:
                ws_app.send(json.dumps(request))
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning("Could not restore subscriptions", exc_info=True)
                break
        self._open_seen = True
        self._opened.set()
        self._start_keepalive(ws_app)
        if self._first_connect:
            self._ready.set()
            with self._in_callback():
                self._emit("connected")
        else:
            self._reconnect_count += 1
            logger.info("WebSocket reconnected (#%d)", self._reconnect_count)
            with self._in_callback():
                self._emit("reconnected")
        logger.info("WebSocket connected to %s", safe_url(self._config.streaming_url))

    def _on_message(self, _ws: Any, raw_message: str) -> None:
        """Decode an incoming frame and dispatch it to the handlers on its routes."""
        with self._in_callback():  # silence is counted again once the handlers have returned
            message = decode_message(raw_message)
            if message is None:
                return
            if WS_ROUTE_ERROR in routes_of(message):
                self._rejection = message
            self._dispatch(message)
            if self._rejection is message and self._ws is not None:
                self._ws.close()  # the server is refusing this socket: leave the loop now

    def _dispatch(self, message: dict[str, Any]) -> None:
        """Hand a decoded frame to every handler on its routes.

        A handler that raises is logged and skipped: it must not break the receive thread.
        """
        _log_ack_error(message)
        for route in routes_of(message):
            for handler in list(self._handlers.get(route, [])):
                try:
                    handler(message)
                except Exception as e:  # pylint: disable=broad-exception-caught
                    _log_handler_error(route, e)

    def _on_error(self, _ws: Any, error: Exception) -> None:
        """Remember a handshake failure so the supervisor can react to its HTTP status."""
        keepalive = self._keepalive
        if keepalive is not None and keepalive.timed_out:
            return  # follow-on error of the socket the keepalive ended (already logged)
        close = close_args_of_frame(error)
        if close is not None:
            # websocket-client 1.8+ hands the peer's close frame to on_error (and then calls
            # on_close with None, None): this is where its code and reason are still visible.
            self._close_args = close
            return
        status = _handshake_status(error)
        if status is not None and not self._opened.is_set():
            self._handshake_status = status
            return
        logger.error("WebSocket error: %s", type(error).__name__)

    def _on_close(self, _ws: Any, close_status_code: int | None, close_msg: str | None) -> None:
        """Keep the close frame's code and reason; the supervisor decides what happens next
        (:meth:`_note_close`). This also runs when we close the socket ourselves."""
        self._opened.clear()
        keepalive = self._keepalive
        if keepalive is not None:
            keepalive.stop()
            if keepalive.timed_out:  # as the async client: 1006, whatever arrived afterwards
                self._close_args = (None, None)
                return
        if close_status_code is not None or self._close_args is None:
            self._close_args = (close_status_code, close_msg)  # else keep the frame from on_error
        logger.debug("WebSocket connection closed (code=%s)", close_status_code)

    def wait(self, timeout_ms: float | None = None) -> None:
        """Block until the supervisor ends (disconnect or unrecoverable error) or timeout.

        Args:
            timeout_ms: Maximum milliseconds to wait, or None to wait indefinitely.
        """
        thread = self._supervisor
        if thread is None or not thread.is_alive():
            return
        try:
            if timeout_ms is None:
                while thread.is_alive():
                    thread.join(timeout=0.5)
            else:
                deadline = time.monotonic() + timeout_ms / 1000
                while thread.is_alive():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    thread.join(timeout=min(0.5, remaining))
        except KeyboardInterrupt:
            logger.info("Interrupted by user (Ctrl+C), disconnecting...")
            self.disconnect()
            raise

    @property
    def is_connected(self) -> bool:
        """Whether a socket is currently open.

        Returns:
            True if the socket is open and the supervisor is running.
        """
        return (
            self._opened.is_set()
            and self._supervisor is not None
            and self._supervisor.is_alive()
        )
