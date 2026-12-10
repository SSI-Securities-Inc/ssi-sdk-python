"""Close code + reason of a WebSocket (stream and Trading WS), and what to do with them.

The server ends a connection it refuses with a close frame (for example code 1008 and
``"Token revoked"``). The SDK keeps that pair as :class:`CloseInfo`, logs it, appends it to the
error of a command still waiting, and hands it to the optional ``on_close`` callback.

The reason text is whatever the server wrote: it is untrusted data and it is **not** a contract
(do not branch on its wording). It is cleaned and shortened once, in :func:`make_close_info`,
before it is stored, logged or put in an error.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = ["CloseInfo", "ABNORMAL_CLOSURE", "MAX_REASON_CHARS", "MAX_REASON_BYTES"]

#: Code reported when the socket dropped without a close frame (RFC 6455 section 7.1.5).
ABNORMAL_CLOSURE = 1006
#: Longest reason kept, in characters ...
MAX_REASON_CHARS = 120
#: ... and in UTF-8 bytes (the protocol allows 123 bytes after the 2-byte code).
MAX_REASON_BYTES = 123

# Unicode categories dropped from a reason: control (CR, LF, NEL, ESC, NUL ...), format (bidi
# overrides, zero-width), surrogate (a lone one is not valid text), line and paragraph separators
# (U+2028, U+2029). They could forge a log line or reorder what the operator reads.
_DROPPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


@dataclass(frozen=True)
class CloseInfo:
    """Why the server closed the WebSocket.

    Attributes:
        code: The WebSocket close code (``1000`` normal, ``1008`` policy violation, ``1011``
            server error ...). ``1006`` means the socket dropped without a close frame.
        reason: Short text the server sent with the close frame: control characters removed, at
            most 120 characters / 123 UTF-8 bytes, never ``None`` (``""`` when absent). It is
            informational only, not a contract.
    """

    code: int
    reason: str = ""

    @property
    def is_normal(self) -> bool:
        """``True`` for 1000 (normal closure) and 1001 (going away)."""
        return self.code in (1000, 1001)


def clean_reason(raw: Any) -> str:
    """Make a server-supplied reason safe to store, log and show: never ``None``."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    if not isinstance(raw, str) or not raw:
        return ""
    text = "".join(ch for ch in raw if unicodedata.category(ch) not in _DROPPED_CATEGORIES).strip()
    kept: list[str] = []
    size = 0
    for ch in text[:MAX_REASON_CHARS]:  # code points: a character is never split
        width = len(ch.encode("utf-8"))
        if size + width > MAX_REASON_BYTES:
            break
        kept.append(ch)
        size += width
    return "".join(kept).rstrip()


def make_close_info(code: Any, reason: Any = "") -> CloseInfo:
    """Build a :class:`CloseInfo` from whatever the transport reported.

    A missing or invalid code (no close frame was received) becomes 1006.
    """
    valid = isinstance(code, int) and not isinstance(code, bool) and 0 < code < 65536
    # int(): websockets reports an IntEnum (CloseCode); keep a plain int in the public value
    return CloseInfo(int(code) if valid else ABNORMAL_CLOSURE, clean_reason(reason))


def close_info_of(connection: Any, error: BaseException | None = None) -> CloseInfo:
    """Close info of a ``websockets`` connection that has ended (or of its exception).

    Looks at the ``ConnectionClosed`` error first, then at the close frame the protocol received,
    then at ``close_code`` / ``close_reason``; no close frame at all means 1006.
    """
    frame = getattr(error, "rcvd", None)
    if frame is None:
        frame = getattr(getattr(connection, "protocol", None), "close_rcvd", None)
    if frame is not None:
        return make_close_info(getattr(frame, "code", None), getattr(frame, "reason", ""))
    return make_close_info(
        getattr(connection, "close_code", None), getattr(connection, "close_reason", "")
    )


_OPCODE_CLOSE = 0x8


def close_args_of_frame(frame: Any) -> tuple[int, str] | None:
    """``(code, reason)`` of a ``websocket-client`` close frame (an ``ABNF``), else ``None``.

    The reason is returned raw: :func:`make_close_info` cleans it. A close frame without a
    status code is 1005 (RFC 6455 section 7.1.5).
    """
    if getattr(frame, "opcode", None) != _OPCODE_CLOSE:
        return None
    data = getattr(frame, "data", b"")
    payload = bytes(data) if isinstance(data, (bytes, bytearray)) else b""
    if len(payload) < 2:
        return 1005, ""
    return int.from_bytes(payload[:2], "big"), payload[2:].decode("utf-8", "replace")


def describe_close(info: CloseInfo) -> str:
    """``code 1008, reason "Token revoked"``; only the code when the reason is empty."""
    if info.reason:
        return f'code {info.code}, reason "{info.reason}"'
    return f"code {info.code}"


def log_close(log: logging.Logger, label: str, info: CloseInfo) -> None:
    """Log a close the server (or the network) caused: info for 1000/1001, warning otherwise."""
    level = logging.INFO if info.is_normal else logging.WARNING
    log.log(level, "%s closed (%s)", label, describe_close(info))


def notify_close(
    handler: Callable[[CloseInfo], Any] | None,
    info: CloseInfo,
    log: logging.Logger,
    *,
    schedule: bool = False,
) -> None:
    """Call the user's ``on_close`` once. It must never take the SDK down, and no lock is held.

    An error in the callback is caught and only its type is logged (at DEBUG): the message may
    echo what the user's code handles. With ``schedule=True`` (async clients) a coroutine result
    is scheduled on the running loop; in the sync clients it is closed unawaited.
    """
    if handler is None:
        return
    try:
        result = handler(info)
        if inspect.isawaitable(result):
            if schedule:
                task = asyncio.ensure_future(result)
                task.add_done_callback(lambda done: _log_task_error(done, log))
            elif inspect.iscoroutine(result):
                result.close()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        log.debug("The on_close callback raised %s", type(exc).__name__)


def _log_task_error(task: asyncio.Future[Any], log: logging.Logger) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.debug("The on_close callback raised %s", type(error).__name__)
