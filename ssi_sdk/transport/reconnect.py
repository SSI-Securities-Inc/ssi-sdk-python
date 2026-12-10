"""Pure policy for WebSocket reconnection (no I/O, shared by the sync and async clients).

These internal helpers work in seconds (what ``asyncio``/``time`` take); the public API of
the SDK uses milliseconds.
"""

from __future__ import annotations

import enum
import logging
import math
import threading
from dataclasses import dataclass
from typing import Any

from ssi_sdk.constant import (
    WS_RATE_LIMIT_BACKOFF_MS,
    WS_RATE_LIMIT_MAX_WAIT_MS,
    WS_RECONNECT_MAX_DELAY_MS,
    WS_TOKEN_REFRESH_LEAD_MS,
    WS_TOKEN_REFRESH_MAX_WAIT_MS,
    WS_TOKEN_REFRESH_MIN_INTERVAL_MS,
)
from ssi_sdk.enums import StreamingMethod

logger = logging.getLogger("ssi_sdk.transport.reconnect")

REPLAY_CAP = 100
"""Most topics re-sent after a reconnect: the server's per-connection limit
(``MaxSubscriptionsPerConnection``, 100 by default), shared by all channels."""


@dataclass(frozen=True)
class ConnectionEvent:
    """A change in the state of a streaming connection (see ``on_connection``).

    ``state`` is one of ``"connected"`` (first connect), ``"reconnected"`` (re-opened after a
    drop, subscriptions restored), ``"disconnected"`` (the socket dropped; a reconnect follows
    when ``auto_reconnect`` is on) and ``"failed"`` (unrecoverable, e.g. a new OTP is needed;
    ``error`` says why and no reconnect will happen).

    A reconnect does not replay: the server does not resume a session, so messages published
    while the socket was down can be lost; the SDK only re-subscribes the same topics.
    """

    state: str
    reconnect_count: int = 0
    error: Exception | None = None


class RejectionKind(enum.Enum):
    """Why the server refused a connection it had already accepted."""

    AUTH = "auth"  # 401/403: the token is not (or no longer) valid
    RATE_LIMITED = "rate_limited"  # 429: more than 10 sockets for this client
    TRANSIENT = "transient"  # 5xx and anything else: try again later


_MAX_BACKOFF_STEPS = 1023  # largest n for which float 2.0 ** n is finite


def backoff_delay(
    attempt: int,
    base: float,
    cap: float = WS_RECONNECT_MAX_DELAY_MS / 1000,
    jitter: float = 0.5,
) -> float:
    """Exponential backoff with jitter, bounded by ``cap`` so a loop can never run hot.

    Args:
        attempt: 0 for the first retry. The exponent is clamped, so any value (very large,
            negative, infinity, NaN, not a number) gives a finite delay; a negative or invalid
            value counts as 0 and a fraction is truncated.
        base: Delay of the first retry in seconds.
        cap: Upper bound of the delay before jitter.
        jitter: A uniform random number in [0, 1); the delay is scaled into
            ``[50%, 100%]`` of the exponential value so many clients do not retry in step.
    Returns:
        Seconds to wait; always at least a small positive floor.
    """
    try:
        steps = int(attempt)
    except OverflowError:  # +/- infinity
        steps = _MAX_BACKOFF_STEPS if attempt > 0 else 0
    except (TypeError, ValueError):  # not a number, NaN
        steps = 0
    # 2.0 ** 1024 raises OverflowError: the exponent is clamped, so a long outage (or a bad
    # counter) can never kill the supervisor. Up to 1023 the value is bit-identical to 2 ** n.
    steps = min(max(steps, 0), _MAX_BACKOFF_STEPS)
    exponential = min(cap, max(base, 0.0) * (2.0**steps))
    return max(0.05, exponential * (0.5 + 0.5 * min(max(jitter, 0.0), 1.0)))


def classify_rejection(message: dict[str, Any]) -> tuple[RejectionKind, float | None]:
    """Classify a ``{"code", "msg"}`` frame sent when the server refuses a connection.

    Returns:
        ``(kind, retry_after_seconds)``; ``retry_after`` is only set when the frame says so.
        ``retryAfter`` is tried first, then ``retry_after``; the first value that reads as a
        number >= 0 wins. A value that cannot be read as a number (text, list, ``bool``, an
        integer too large for a float, ...) or is NaN or negative counts as missing, so it never
        raises and never hides the kind read from ``code``. Infinity is kept here and
        ``rate_limit_wait`` turns it into the floor.

    Note:
        The server does not send ``retryAfter`` in these frames, so in practice it is ``None``
        and the default wait applies (``rate_limit_wait`` for a 429). The key is still read in
        case a gateway or a later server version adds it.
    """
    try:
        code = int(str(message.get("code")).strip())
    except (TypeError, ValueError):
        code = 0
    retry_after = None
    for key in ("retryAfter", "retry_after"):
        try:
            value = _seconds_or_none(message[key])
        except (KeyError, TypeError):
            continue
        if value is not None and value >= 0:
            retry_after = value
            break
    if code in (401, 403):
        return RejectionKind.AUTH, retry_after
    if code == 429:
        return RejectionKind.RATE_LIMITED, retry_after
    return RejectionKind.TRANSIENT, retry_after


def _seconds_or_none(value: Any) -> float | None:
    """``value`` as a float, or None when it cannot be read as one (never raises, logs nothing).

    ``bool`` is refused (JSON ``true`` is not a duration). ``float()`` of an ``int`` too large
    for a float raises ``OverflowError``: that also counts as unreadable.
    """
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def rate_limit_wait(retry_after: float | None) -> float:
    """Seconds to wait after a 429: ``retry_after`` clamped to [floor, ceiling].

    The floor is ``WS_RATE_LIMIT_BACKOFF_MS`` and the ceiling ``WS_RATE_LIMIT_MAX_WAIT_MS``
    (both in milliseconds in ``ssi_sdk.constant``). A missing, unreadable, NaN, infinite or
    negative value gives the floor. The ceiling keeps the value in range for ``asyncio.sleep``
    and ``threading.Event.wait``, so a huge value can never stall or kill the supervisor.
    """
    floor = WS_RATE_LIMIT_BACKOFF_MS / 1000
    ceiling = WS_RATE_LIMIT_MAX_WAIT_MS / 1000
    seconds = _seconds_or_none(retry_after)
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return floor
    return min(max(seconds, floor), ceiling)


def seconds_until_refresh(
    expires_at: float | int | None, now: float, lead: float = WS_TOKEN_REFRESH_LEAD_MS / 1000
) -> float | None:
    """Seconds until the socket should be re-opened with a fresh token.

    The server only checks the JWT when a socket connects and never closes one whose token
    expires, so the client has to cycle the connection itself.

    Args:
        expires_at: Epoch seconds when the credentials stop working (the earlier of the
            access and refresh token); ``0``/None means unknown.
        now: Current epoch seconds.
        lead: How far ahead of the expiry to reconnect.
    Returns:
        Seconds to wait (>= 0), or None when no expiry is known (never refresh proactively).
        An expiry that is None, ``0``, negative, NaN, infinite or not readable as a float (an
        integer too large for a float, ``bool``, ...) counts as unknown; this never raises. An
        expiry already past gives 0 (refresh now). Not capped: see ``next_refresh_wait``.
    """
    expiry = _seconds_or_none(expires_at)
    if expiry is None or not math.isfinite(expiry) or expiry <= 0:
        return None
    seconds = expiry - lead - now
    if math.isnan(seconds):
        return None
    return max(0.0, seconds)


def next_refresh_wait(
    expires_at: float | int | None, now: float, lead: float = WS_TOKEN_REFRESH_LEAD_MS / 1000
) -> tuple[float, bool] | None:
    """The next wait of the token-refresh timer: ``(seconds, due)``, or None when unknown.

    A refresh up to ``WS_TOKEN_REFRESH_MAX_WAIT_MS`` (24 h) away is waited for in one go, with
    the same value as ``seconds_until_refresh`` and ``due=True``. A refresh further away gives
    ``(24 h, False)``: wait that long, then read the expiry and the clock again and call this
    once more (no reconnect, no new token in between). The wait is always finite and in range
    for ``asyncio.sleep`` and ``threading.Event.wait``. None means no proactive refresh.
    """
    cap = WS_TOKEN_REFRESH_MAX_WAIT_MS / 1000
    seconds = seconds_until_refresh(expires_at, now, lead)
    if seconds is None:
        return None
    return (seconds, True) if seconds <= cap else (cap, False)


def refresh_gap_wait(
    last_refresh: float | None,
    now: float,
    minimum: float = WS_TOKEN_REFRESH_MIN_INTERVAL_MS / 1000,
) -> float:
    """Extra seconds to hold a due proactive token refresh so two of them are ``minimum`` apart.

    Args:
        last_refresh: Monotonic seconds of the previous proactive refresh, or None when there
            was none since ``connect()`` (the first one is never held).
        now: Current monotonic seconds (same clock as ``last_refresh``).
        minimum: Shortest time between two proactive refreshes
            (``WS_TOKEN_REFRESH_MIN_INTERVAL_MS``).
    Returns:
        Seconds to wait, in ``[0, minimum]``; 0 once ``minimum`` has passed. A clock that went
        backwards or a value that is not a finite number gives ``minimum``. The refresh is only
        delayed, never dropped, and never by more than ``minimum``. Never raises.
    """
    if last_refresh is None:
        return 0.0
    last, current = _seconds_or_none(last_refresh), _seconds_or_none(now)
    if last is None or current is None:
        return minimum
    elapsed = current - last
    if not math.isfinite(elapsed) or elapsed < 0:
        return minimum
    return min(minimum, max(0.0, minimum - elapsed))


class SubscriptionBook:
    """Remembers what was subscribed so it can be re-sent after a reconnect.

    Thread-safe: ``record``/``requests``/``clear`` may be called from different threads (the
    sync client records on the caller's thread and replays on the socket thread). A lock guards
    the shared dictionaries and is never held while logging or doing I/O.
    """

    def __init__(self) -> None:
        """Start with nothing subscribed."""
        # lower-cased channel -> (channel as first written, {lower-cased topic -> topic as
        # first written}); both keep the order they were added in. The server compares
        # channels and topics without regard to case, so "ACB" and "acb" are one subscription.
        self._channels: dict[str, tuple[str, dict[Any, Any]]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(value: Any) -> Any:
        """Case-insensitive key of a channel or topic (non-strings are kept as they are)."""
        return value.lower() if isinstance(value, str) else value

    def record(self, request: dict[str, Any]) -> None:
        """Apply an outgoing subscribe/unsubscribe request to the book (others are ignored).

        An unsubscribe without ``topics`` (missing, ``None`` or empty) is the server's
        "unsubscribe everything on this channel" and clears that channel. A ``topics`` value
        that is neither a list nor missing is ignored.
        """
        with self._lock:
            self._record(request)

    def _record(self, request: dict[str, Any]) -> None:
        """``record`` without the lock (the caller holds it)."""
        method = str(request.get("method", "")).lower()
        channel = request.get("channel")
        topics = request.get("topics")
        if not isinstance(channel, str):
            return
        key = self._key(channel)
        if method == StreamingMethod.SUBSCRIBE.value:
            if not isinstance(topics, list) or not topics:
                return
            entry = self._channels.setdefault(key, (channel, {}))
            for topic in topics:
                entry[1].setdefault(self._key(topic), topic)
        elif method == StreamingMethod.UNSUBSCRIBE.value:
            if topics is None or (isinstance(topics, list) and not topics):
                self._channels.pop(key, None)
                return
            if not isinstance(topics, list):
                return
            entry = self._channels.get(key)
            if entry is None:
                return
            for topic in topics:
                entry[1].pop(self._key(topic), None)
            if not entry[1]:
                self._channels.pop(key, None)

    def requests(self) -> list[dict[str, Any]]:
        """One subscribe request per channel that has topics, ready to send again.

        At most ``REPLAY_CAP`` topics are returned in total (the server allows that many per
        connection across all channels and drops the rest); when more were remembered a warning
        with the two counts is logged, never the topics.
        """
        with self._lock:
            # A private copy, so nothing below reads a dictionary another thread can change.
            channels = [
                (channel, list(topics.values())) for channel, topics in self._channels.values()
            ]
        result: list[dict[str, Any]] = []
        remembered = sum(len(topics) for _, topics in channels)
        room = REPLAY_CAP
        for channel, topics in channels:
            if room <= 0:
                break
            if not topics:
                continue
            chosen = topics[:room]
            room -= len(chosen)
            result.append(
                {
                    "method": StreamingMethod.SUBSCRIBE.value,
                    "channel": channel,
                    "topics": chosen,
                }
            )
        if remembered > REPLAY_CAP:
            logger.warning(
                "Remembered %d subscriptions, more than the server's limit of %d per connection; "
                "re-sending only the first %d",
                remembered,
                REPLAY_CAP,
                REPLAY_CAP,
            )
        return result

    def clear(self) -> None:
        """Forget everything (the caller is done with the connection)."""
        with self._lock:
            self._channels.clear()
