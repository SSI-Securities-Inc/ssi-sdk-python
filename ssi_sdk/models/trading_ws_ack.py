"""The ack the Trading WS sends for a ``SUBSCRIBE`` and the text analysis the SDK does on it.

The ack is a frame ``{"method", "channel", "status", "message"}`` with no ``id``. Everything
here works on the TEXT of ``message``: the server gives no structured field for the topics it
refused, so the parse is best effort and may stop matching if the wording changes.

The server writes the names of the refused topics (they carry an account number) into
``message`` for ``Invalid``, ``Denied (scope)`` and ``Denied (account)``, and only a count for
``Rejected (subscription limit reached)``. FAIL CLOSED: the server text is NEVER handed to the
caller. The ``message`` of a result is a summary the SDK builds from the parts it recognised
(fixed wording plus numbers); any text it does not recognise is dropped and flagged with
``unparsed``. So a change of the server wording can make the result poorer, never leak a topic
name.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MAX_ACK_MESSAGE_CHARS",
    "MAX_STATUS_CHARS",
    "REJECT_CATEGORIES",
    "RejectedCategory",
    "SubscribeAckResult",
    "UNKNOWN_ACK_STATUS",
    "clean_ack_text",
    "subscribe_ack_from_frame",
]

#: Longest ``message`` (characters) kept in a result or error.
MAX_ACK_MESSAGE_CHARS = 200

#: The refusal categories the server writes after the summary of an ack.
REJECT_CATEGORIES = (
    "Invalid",
    "Denied (scope)",
    "Denied (account)",
    "Rejected (subscription limit reached)",
)
_LIMIT_CATEGORY = "Rejected (subscription limit reached)"

#: The only ``status`` values the SDK accepts from an ack. Anything else becomes
#: :data:`UNKNOWN_ACK_STATUS` (the value is never echoed).
_STATUS_ALLOWLIST = frozenset({"ok", "error"})
#: Longest raw ``status`` (characters) that is looked at; a longer one is not accepted.
MAX_STATUS_CHARS = 32
#: ``status`` of a result whose ack did not carry exactly ``ok`` or ``error``.
UNKNOWN_ACK_STATUS = "unknown"


@dataclass(frozen=True)
class RejectedCategory:
    """One refusal category found in the text of an ack.

    Attributes:
        category: One of :data:`REJECT_CATEGORIES`.
        count: How many topics fell in the category: the number the server gave for
            ``Rejected``, or the number of names it listed (counted, not kept) for the others.
            ``None`` when it could not be read.
    """

    category: str
    count: int | None


@dataclass(frozen=True)
class SubscribeAckResult:
    """The typed result of a subscribe that waited for its ack.

    Attributes:
        method: Echo of the method the client sent (``SUBSCRIBE``), cleaned.
        channel: Echo of the channel the client sent (``TRADING``), cleaned.
        status: Only ``ok`` or ``error`` (lower case; the server value is trimmed and compared
            without regard to ASCII case). Any other value (missing, empty, not a string, longer
            than 32 characters, with control characters, ``denied``...) is NOT echoed: it is
            ``unknown`` and ``unparsed`` is ``True``. ``subscribe_with_ack`` raises
            ``TradingWSError`` for ``error`` and for ``unknown``, so its result is always ``ok``.
        message: A summary BUILT BY THE SDK from the parts of the server text it recognised, for
            example ``Subscribed to 2 topic(s). Denied (account): 1 topic(s)``; empty when
            nothing was recognised. It is never the server text itself and holds no topic name.
            Do not branch on it: use ``subscribed``, ``rejected`` and ``partial``.
        subscribed: ``N`` of ``Subscribed to N topic(s)`` (it also counts duplicate topics);
            ``None`` when not found.
        rejected: Refusal categories found in the text (text based, see the module note); empty
            when none.
        partial: ``status`` is ``ok`` but at least one topic was refused: the subscribe only
            partly worked.
        unparsed: ``True`` only when part of the server text was NOT recognised and was dropped
            (the wording changed, ``message`` is not a string, or ``status`` is not ``ok`` or
            ``error``). The dropped text may have held
            topic names, so it is not exposed; treat the result as incomplete and check the
            subscription by other means.
    """

    method: str
    channel: str
    status: str
    message: str
    subscribed: int | None
    rejected: list[RejectedCategory]
    partial: bool
    unparsed: bool = False


# Control (incl. CR/LF), format (bidi overrides, zero-width), line/paragraph separators and lone
# surrogates are removed. Runs of everything outside printable ASCII are looked at one character
# at a time; plain text is never touched, so the cost is linear in the length.
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_NON_ASCII_RUN = re.compile(r"[^\x20-\x7e]+")


def _drop_unsafe(text: str) -> str:
    return _NON_ASCII_RUN.sub(
        lambda run: "".join(c for c in run.group() if unicodedata.category(c) not in _UNSAFE_CATEGORIES),
        text,
    )


def clean_ack_text(text: Any, limit: int = MAX_ACK_MESSAGE_CHARS) -> str:
    """Remove control characters, trim and cut to ``limit`` characters; ``""`` for a non-string."""
    if not isinstance(text, str) or text == "":
        return ""
    return _drop_unsafe(text).strip()[:limit].rstrip()


# ``. Category: `` markers the server inserts. Linear: no nested or overlapping quantifiers.
_MARKER = re.compile(
    r"\.\s*(Invalid|Denied \(scope\)|Denied \(account\)|Rejected \(subscription limit reached\)):\s*"
)
_LIMIT_COUNT = re.compile(r"([0-9]{1,9})\s+topic\(s\)\.?")
# Heads the server writes before the categories. Only these exact texts, or
# "Subscribed to N topic(s)", are rebuilt into the message; nothing else is.
_SUBSCRIBED_HEAD = re.compile(r"Subscribed to ([0-9]{1,9}) topic\(s\)\.?")
_KNOWN_HEADS = (
    "No valid topics to subscribe",
    "Only TRADING channel is supported",
    "Unknown method",
)


def _parse_message(text: str) -> tuple[str, list[RejectedCategory], bool]:
    """Split ``text`` into ``(head, categories, stray)``; ``stray`` = unknown text after a count."""
    matches = list(_MARKER.finditer(text))
    if not matches:
        return text, [], False
    head = text[: matches[0].start()]
    rejected: list[RejectedCategory] = []
    stray = False
    for i, match in enumerate(matches):
        category = match.group(1)
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip()
        count: int | None = None
        if category == _LIMIT_CATEGORY:
            found = _LIMIT_COUNT.match(body)
            count = int(found.group(1)) if found else None
            # anything but "N topic(s)" is unknown text: dropped and flagged
            if found is None or body[found.end() :].strip() != "":
                stray = True
        elif body != "":
            count = sum(1 for name in body.split(",") if name.strip() != "")
        rejected.append(RejectedCategory(category, count))
    return head, rejected, stray


def _read_head(head: str) -> tuple[str, int | None, bool]:
    """``(sdk_text, subscribed, unparsed)`` for the text before the first category."""
    trimmed = head.strip()
    if trimmed == "":
        return "", None, False
    found = _SUBSCRIBED_HEAD.match(trimmed)
    if found is not None:
        n = int(found.group(1))
        return f"Subscribed to {n} topic(s)", n, trimmed[found.end() :].strip() != ""
    for known in _KNOWN_HEADS:
        if trimmed in (known, known + "."):
            return known, None, False
    return "", None, True


def _describe(item: RejectedCategory) -> str:
    return item.category if item.count is None else f"{item.category}: {item.count} topic(s)"


def _read_status(value: Any) -> str:
    """``ok`` or ``error`` (lower case) for an allowed status, else :data:`UNKNOWN_ACK_STATUS`.

    The raw value is looked at only here and is never copied. Case is folded for ASCII only:
    a non-ASCII text never matches (the Kelvin sign, for one, lower-cases to ``k``).
    """
    if not isinstance(value, str) or len(value) > MAX_STATUS_CHARS:
        return UNKNOWN_ACK_STATUS
    text = value.strip()
    if text.isascii() and text.lower() in _STATUS_ALLOWLIST:
        return text.lower()
    return UNKNOWN_ACK_STATUS


def subscribe_ack_from_frame(frame: dict[str, Any]) -> SubscribeAckResult:
    """Build the result from an ack frame. Never raises on a frame of any shape.

    FAIL CLOSED: the ``message`` of the result is built here from recognised parts only (fixed
    wording and numbers); no server text and no topic name is copied into it. ``status`` is
    ``ok``, ``error`` or ``unknown`` (flagged ``unparsed``); the caller decides what ``error`` and
    ``unknown`` mean (``subscribe_with_ack`` raises for both).
    """
    raw = frame.get("message")
    is_text = isinstance(raw, str)
    # a message that is neither text nor empty cannot be read: dropped and flagged
    odd = not is_text and raw is not None
    head, rejected, stray = _parse_message(_drop_unsafe(raw) if is_text else "")
    head_text, subscribed, head_unparsed = _read_head(head)
    message = clean_ack_text(". ".join(p for p in [head_text, *map(_describe, rejected)] if p))
    status = _read_status(frame.get("status"))
    return SubscribeAckResult(
        method=clean_ack_text(frame.get("method"), 64),
        channel=clean_ack_text(frame.get("channel"), 64),
        status=status,
        message=message,
        subscribed=subscribed,
        rejected=rejected,
        partial=status == "ok" and len(rejected) > 0,
        unparsed=odd or stray or head_unparsed or status == UNKNOWN_ACK_STATUS,
    )
