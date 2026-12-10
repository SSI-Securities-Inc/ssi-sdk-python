"""One-line DEBUG records for REST calls: the request that was sent and the answer that came back.

Every value that could identify a person, open an account or replay a call is hidden BEFORE the
text reaches any logger. Nothing here may raise into the caller: when a field cannot be made safe
it is replaced by a fixed text and the call goes on.

Design notes
- The masking is linear in the text length: a fixed number of regex passes, each a single
  left-to-right scan; every repeat is one character class or two disjoint alternatives, and a
  scan that could start inside a long word is anchored at the start of the word.
- JSON is never walked by recursion: the depth is measured first (and refused beyond
  ``MAX_JSON_DEPTH``), then the tree is printed with an explicit stack.
- A large body is not read whole: only a prefix (a window) is made safe, then cut. A secret that
  starts inside the window and ends outside it is hidden up to the end of the window.
- Nothing is computed unless the logger is enabled for DEBUG (see ``start``).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from functools import lru_cache
from typing import Any
from urllib.parse import unquote_plus, urlsplit

REDACTED = "[redacted]"
BODY_FAILED = "[redacted: unable to log body]"
HEADERS_FAILED = "[redacted: unable to log headers]"
QUERY_FAILED = "[redacted: unable to log query]"
AUTH_BODY = "[redacted: auth body]"

MAX_FIELD_BYTES = 4096  # a query, the headers or a body is cut to this many bytes (after masking)
MAX_INPUT_BYTES = 4 * 1024 * 1024  # a body above this is not read for the log
MAX_JSON_DEPTH = 64  # a deeper document is refused (fail closed)
BUDGET_SECONDS = 0.25  # time one call may spend making one field safe (fail closed beyond)
WHOLE_BYTES = 64 * 1024  # a body up to this size is made safe whole; a larger one by a prefix
WINDOW_BYTES = (16 * 1024, 128 * 1024)  # prefixes tried, smallest first, until enough text shows
WINDOW_MARGIN = 512  # text a prefix must give beyond the cut line (the end of a prefix is rough)
CACHED_KEY_MAX = 128  # a key longer than this is classified at once, never kept in the cache
CACHED_KEYS = 1024  # how many short keys the cache keeps

AUTH_PATH_PREFIX = "/api/v3/auth/"  # token, refresh and OTP request: their bodies are never shown
TRADING_PATH_PREFIX = "/api/v3/trading/"  # a ``code`` in the REQUEST body of these is an OTP
DOWNLOAD_PATH = "/api/v3/data/download"  # the only path a file link may point at

# -- what is hidden ------------------------------------------------------------------------
# One place to edit. A key is compared after dropping ``_``, ``-`` and spaces and lower-casing, so
# ``api_secret``, ``apiSecret`` and ``API-SECRET`` are one key. A key that CONTAINS one of these
# parts is hidden whole (a short part such as ``pin`` can hide a harmless key: that is accepted).
FULL_KEY_PARTS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "key",
    "signature",
    "otp",
    "pin",
    "session",
    "authoriz",
    "cookie",
    "datalink",
    "transactionid",
    "idnumber",
    "identity",
    "idcard",
    "passport",
    "cccd",
    "cmnd",
    "clientid",
    "deviceid",
    "username",
    "accountname",
)
# Hidden but for the last three characters (``***789``); three characters or fewer: hidden whole.
ACCOUNT_KEY_PARTS: tuple[str, ...] = ("account", "custody")
ACCOUNT_KEY_EXCEPTIONS: tuple[str, ...] = ("accounttype",)
# Headers whose VALUE is shown (all others: name only). Compared in lower case.
SAFE_HEADERS: frozenset[str] = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "content-encoding",
        "content-length",
        "content-type",
        "date",
        "retry-after",
        "user-agent",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        # request / trace ids a server may return, useful when reporting a problem
        "request-id",
        "traceparent",
        "trace-id",
        "x-amzn-requestid",
        "x-amzn-trace-id",
        "x-correlation-id",
        "x-request-id",
        "x-trace-id",
    }
)

# -- character normalisation ---------------------------------------------------------------
_SPACE_CODES = (
    list(range(0x20))
    + list(range(0x7F, 0xA0))
    + [0xA0, 0x1680, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000]
    + list(range(0x2000, 0x200B))
)
_DROP_CODES = (
    [0xAD, 0x61C, 0x180E, 0xFEFF]
    + list(range(0x200B, 0x2010))
    + list(range(0x202A, 0x202F))
    + list(range(0x2060, 0x2070))
    + list(range(0xFFF9, 0xFFFC))
)
_NORMALIZE: dict[int, str | None] = {c: " " for c in _SPACE_CODES}
_NORMALIZE.update({c: None for c in _DROP_CODES})
_NEEDS_NORMALIZE = re.compile("[" + "".join(re.escape(chr(c)) for c in _NORMALIZE) + "]")

# -- text patterns -------------------------------------------------------------------------
_KEYWORDS = (
    r"(?:token|secret|passw(?:or)?d|key|signature|otp|pin|session|authoriz|cookie|data_?link"
    r"|transaction[_-]?id|id[_-]?number|identity|id[_-]?card|passport|cccd|cmnd|client[_-]?id"
    r"|device[_-]?id|user[_-]?name|account|custody)"
)
_NAME_CHARS = r"[A-Za-z0-9_-]"
_VALUE_END = r"[^ &;,\"')}\]\\]"
_DELIMITER = r"(?:[ &;,\"')}\]\\]|$)"
# A value may start with a bracketed group (``[redacted]``, ``["a","b"]``): the group is part of it.
_VALUE_BODY = r"(?:\[[^\]]{0,200}\])?" + _VALUE_END + r"*"
# Between ``Bearer`` and its value: a space, ``:``, ``=``, a plus (a space once a form is read) or
# the percent form of a space or a plus (``%20``, ``%2B``; encoded twice: ``%2520``, ``%252B``).
_BEARER_SEP = r"(?:[ :=+]|%2[0bB]|%252[0bB])"
# ``Bearer`` may repeat (``Bearer Bearer abc``): every word of the run is part of the match.
_BEARER = re.compile(
    r"bearer(?:" + _BEARER_SEP + r"+bearer)*" + _BEARER_SEP + r"+(?:\[[^\]]{0,200}\]"
    + _VALUE_END + r"*|" + _VALUE_END + r"+)",
    re.IGNORECASE,
)
# What may sit between a name and a quoted value without being a value: ``:``, ``=``, ``,``,
# spaces and comments (``/*..*/``, ``//..``). Bounded; every alternative starts with another char.
_JUNK = r"(?:[ :=,]|/\*[^*\"'\\]{0,32}\*/|//[^\"'\\]{0,32})*"
# name, optional closing quote of the name, ``=`` / ``:`` / ``%3D``, then the value: quoted (to the
# matching quote; an unclosed quote runs to the end), escaped-quoted (``\"``), or bare (to a
# delimiter). A name is the keyword plus at most 64 name characters (taken in one step, no
# backtracking into it); a name of 96 characters or more is hidden whatever it says (a way round
# that limit). A value that is already ``[redacted]`` is left alone (no second pass over it).
# After the ``=`` / ``:`` the junk above may follow when a quote comes next (``"k"::"v"``). Without
# any ``=`` / ``:``, a quoted name must still be followed by junk and a quoted value that is not
# itself a key (``"k" "v"``, ``"k",:"v"``).
_NAMED_SOURCE = (
    r"(?P<pre>(?P<name>" + _KEYWORDS + r"(?=(?P<tail>" + _NAME_CHARS + r"{0,64}))(?P=tail)"
    r"|(?<!" + _NAME_CHARS + r")" + _NAME_CHARS + r"{96,})"
    r"(?:(?:\\*[\"'])?[ ]*(?:=|:|%3[dD])(?=(?P<gap> *))(?P=gap)"
    r"(?:(?=(?P<junk>" + _JUNK + r"))(?P=junk)(?=[\"']))?"
    r"|\\*[\"'](?=(?P<junk2>" + _JUNK + r"))(?P=junk2)"
    r"(?=\"(?!(?:[^\"\\]|\\.)*\" *:))))"
    r"(?!\"?(?:bearer )?\[redacted\][\"']?" + _DELIMITER + r")"
    r"(?:(?P<o1>\")(?P<v1>(?:[^\"\\]|\\.)*)(?P<c1>\"?)"
    r"|(?P<o2>')(?P<v2>(?:[^'\\]|\\.)*)(?P<c2>'?)"
    r"|(?P<o3>\\+\")(?P<v3>[^\"]*)(?P<c3>\"?)"
    r"|(?P<o4>\\+')(?P<v4>[^']*)(?P<c4>'?)"
    r"|(?P<v5>" + _VALUE_BODY + r"))"
)
# The pattern holds lower-case keywords only; it runs on a lower-cased copy of the text (a scan
# that ignores case is about thirty times slower) and the original text supplies the values.
_NAMED = re.compile(_NAMED_SOURCE)
_NAMED_ANY_CASE = re.compile(_NAMED_SOURCE, re.IGNORECASE)
# A URL: scheme, host and path are kept, the query and the fragment are dropped.
_URL = re.compile(
    r"(?P<head>https?(?::|%3[aA])(?:\\?/|%2[fF]){2}(?:[^ ?#\"'<>%]|%(?!3[fF]|23))*)"
    r"(?P<query>(?:[?#]|%3[fF]|%23)[^ \"'<>]*)?",
    re.IGNORECASE,
)
_JWT = re.compile(
    r"(?<!" + _NAME_CHARS + r")" + _NAME_CHARS + r"{8,}\." + _NAME_CHARS + r"{8,}\."
    + _NAME_CHARS + r"{8,}"
)
# An escape that becomes a control or space character once the JSON is read (tab, newline,
# ``\u00a0``...).
_ESCAPED_SPACE = re.compile(r"\\[tnrbfu]")
# A JSON string whose closing quote is optional: the match cannot fail, so an unclosed string is
# read to the end once and no scan restarts at its next quote (linear).
_STRING = r'"[^"\\]*(?:\\.[^"\\]*)*'
_NOT_STRUCTURE = re.compile(_STRING + r'"?|[^\[\]{}"]+', re.DOTALL)
_JSON_TOKEN = re.compile(_STRING + r'("?)|[\[\]{},:]|[^\s"\[\]{},:]+', re.DOTALL)
_BLOCK = 4096  # characters or tokens handled between two looks at the clock
# ``name=value`` of an account or identity in a URL query (httpx logs the full URL).
_IDENT_IN_URL = re.compile(
    r"(?i)(?P<name>(?:account|custody|client[_-]?id|device[_-]?id|user[_-]?name|id[_-]?number)"
    r"[A-Za-z0-9_-]{0,64})=(?P<value>[^&\s\"'#]*)"
)


class _BudgetExceeded(Exception):
    """The masking took longer than ``BUDGET_SECONDS``."""


class _TooDeep(Exception):
    """A JSON document nested deeper than ``MAX_JSON_DEPTH``."""


class _BrokenJson(Exception):
    """A document that is not valid JSON and may hold a secret: its text cannot be trusted."""


def _check(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise _BudgetExceeded


def _classify_key(key: str, request_code: bool = False) -> int:
    """0: shown, 1: hidden whole, 2: hidden but for the last three characters."""
    lowered = key.lower()
    for char in "_- \t":
        lowered = lowered.replace(char, "")
    if request_code and lowered == "code":
        return 1
    if any(part in lowered for part in FULL_KEY_PARTS):
        return 1
    if any(part in lowered for part in ACCOUNT_KEY_PARTS):
        return 0 if any(skip in lowered for skip in ACCOUNT_KEY_EXCEPTIONS) else 2
    return 0


_classify_short = lru_cache(maxsize=CACHED_KEYS)(_classify_key)


def _classify(key: str, request_code: bool = False) -> int:
    """``_classify_key`` with a bounded cache: a key a server sends can be any size or number, so
    only short keys are kept (at most ``CACHED_KEYS`` of them)."""
    if len(key) > CACHED_KEY_MAX:
        return _classify_key(key, request_code)
    return _classify_short(key, request_code)


def _flat(text: str) -> str:
    """``text`` without control characters, Unicode spaces or invisible format characters."""
    if _NEEDS_NORMALIZE.search(text):
        return text.translate(_NORMALIZE)
    return text


def mask_account(value: object) -> str:
    """An account number shown by its last three characters; three or fewer: hidden whole."""
    text = _flat(str(value)).strip()
    return REDACTED if len(text) <= 3 else "***" + text[-3:]


def _named_value(match: re.Match[str], source: str) -> str:
    """The text that replaces one ``name=value`` match; ``source`` is the original text (the
    match may come from a lower-cased copy of it, with the same offsets)."""
    name = match.group("name")
    kind = _classify(name)
    if kind == 0 and len(name) < 96:
        return source[match.start() : match.end()]  # looked sensitive but is not (``accountType``)
    for index in "1234":
        opener = match.group("o" + index)
        if opener is not None:
            closer = match.group("c" + index)
            value = source[match.start("v" + index) : match.end("v" + index)]
            break
    else:
        opener = closer = ""
        value = source[match.start("v5") : match.end("v5")]
    shown = mask_account(value) if kind == 2 else REDACTED
    return source[match.start("pre") : match.end("pre")] + opener + shown + closer


def _hide_named(text: str) -> str:
    lowered = text.lower()
    pattern, haystack = (_NAMED, lowered) if len(lowered) == len(text) else (_NAMED_ANY_CASE, text)
    parts: list[str] = []
    pos = 0
    for match in pattern.finditer(haystack):
        parts.append(text[pos : match.start()])
        parts.append(_named_value(match, text))
        pos = match.end()
    if not parts:
        return text
    parts.append(text[pos:])
    return "".join(parts)


# An account number a server repeats in a sentence, without a ``name=`` in front of it
# (``account ABC12345 not found``): the word for an account, an optional ``no``/``number``, then a
# word of four or more letters/digits that holds a digit. Kept to the last three characters.
_ACCOUNT_IN_SENTENCE = re.compile(
    r"(?P<pre>(?<![a-z0-9])(?:account|acct|tài khoản|tiểu khoản|tai khoan|tieu khoan)"
    r"(?:[ ]+(?:no|number|num|id|code)\.?)?[ ]+)(?P<value>(?=[a-z0-9-]*[0-9])[a-z0-9-]{4,})"
)


def _hide_account_in_sentence(text: str) -> str:
    lowered = text.lower()
    if len(lowered) != len(text):
        return text
    parts: list[str] = []
    pos = 0
    for match in _ACCOUNT_IN_SENTENCE.finditer(lowered):
        parts.append(text[pos : match.start("value")])
        parts.append(mask_account(text[match.start("value") : match.end("value")]))
        pos = match.end("value")
    if not parts:
        return text
    parts.append(text[pos:])
    return "".join(parts)


def _url_head(match: re.Match[str]) -> str:
    return match.group("head") + ("?" + REDACTED if match.group("query") else "")


def redact_text(text: str, deadline: float | None = None) -> str:
    """``text`` with every secret shape hidden. Order: characters, ``Bearer``, ``name=value``,
    URLs (query dropped), JWT-looking strings. Each pass is one linear scan."""
    text = _flat(text)
    _check(deadline)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    _check(deadline)
    text = _hide_named(text)
    text = _hide_account_in_sentence(text)
    _check(deadline)
    text = _URL.sub(_url_head, text)
    _check(deadline)
    text = _JWT.sub(REDACTED, text)
    _check(deadline)
    return text


def mask_identifiers_in_url_text(text: str) -> str:
    """For the log records of httpx/httpcore: the account and identity values of a URL query."""

    def hide(match: re.Match[str]) -> str:
        name = match.group("name")
        kind = _classify(name)
        if kind == 0:
            return match.group(0)
        shown = mask_account(match.group("value")) if kind == 2 else REDACTED
        return name + "=" + shown

    return _IDENT_IN_URL.sub(hide, text)


def cut(text: str, limit: int = MAX_FIELD_BYTES) -> str:
    """``text`` cut to ``limit`` UTF-8 bytes at a character boundary, with the size of the cut."""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= limit:
        return raw.decode("utf-8")
    kept = raw[:limit].decode("utf-8", "ignore")
    return f"{kept} [truncated {len(raw) - len(kept.encode('utf-8'))} bytes]"


def _redact_long(text: str, deadline: float, limit: int, prepare: Any = None) -> str:
    """A ``text`` above ``WHOLE_BYTES`` made safe by a prefix only, as a body is: windows from the
    smallest up, until enough text shows. The rest is never scanned and never shown. ``prepare``
    (for example ``unquote_plus``) is applied to the prefix. The result is cut to ``limit`` bytes
    and ends with the size of what was left out."""
    for window in WINDOW_BYTES:
        part = text[:window]
        masked = redact_text(prepare(part) if prepare else part, deadline)
        if len(masked) >= limit + WINDOW_MARGIN:
            break
    unread = len(text[window:].encode("utf-8", "replace"))
    if not unread:
        return cut(masked, limit)
    raw = masked.encode("utf-8", "replace")
    kept = raw[:limit].decode("utf-8", "ignore")
    return f"{kept} [truncated {len(raw) - len(kept.encode('utf-8')) + unread} bytes]"


# -- JSON ----------------------------------------------------------------------------------


def _too_deep(text: str, deadline: float | None = None) -> bool:
    """True when the brackets outside strings nest deeper than ``MAX_JSON_DEPTH``. Strings (an
    unclosed one runs to the end) and other text are dropped in one scan; the brackets left are
    counted in blocks, the clock is read between blocks."""
    brackets = _NOT_STRUCTURE.sub("", text)
    depth = 0
    for start in range(0, len(brackets), _BLOCK):
        _check(deadline)
        for char in brackets[start : start + _BLOCK]:
            if char in "[{":
                depth += 1
                if depth > MAX_JSON_DEPTH:
                    return True
            elif depth:
                depth -= 1
    return False


_SENSITIVE_PART = re.compile(
    "|".join(re.escape(part) for part in FULL_KEY_PARTS + ACCOUNT_KEY_PARTS) + "|bearer"
)
_DROP_SEPARATORS = str.maketrans("", "", "_- ")


def _may_hold_secret(text: str) -> bool:
    """True when ``text`` shows a sensitive word (``token``, ``bearer``, an account word...) once
    case, ``_``, ``-`` and spaces are ignored, or holds a backslash (an escaped name cannot be
    read here). A broken document that does not is shown as it is (it can be told from a cut
    one: see ``_closed_prefix``, which closes a window on a whole value)."""
    if "\\" in text:
        return True
    squeezed = _flat(text).lower().translate(_DROP_SEPARATORS)
    return _SENSITIVE_PART.search(squeezed) is not None


def _closed_prefix(text: str, deadline: float | None) -> tuple[str, str, int] | None:
    """The longest start of ``text`` that ends after a whole value, with the brackets still open
    there closed, as ``(document, closers, end)``; None when no such point exists. What follows
    the point (a value cut short, a key, a comma) is left out, so it is never shown."""
    stack: list[str] = []
    safe_end = safe_depth = 0
    previous = ""
    length = len(text)
    for count, match in enumerate(_JSON_TOKEN.finditer(text)):
        if not count % _BLOCK:
            _check(deadline)
        token = match.group()
        first = token[0]
        if first == '"':
            if not match.group(1):
                break  # the string is not closed: the window ends inside it
            if stack and stack[-1] == "{" and previous != ":":
                previous = "k"  # a key: not a value
                continue
            safe_end, safe_depth, previous = match.end(), len(stack), "v"
        elif first in "[{":
            stack.append(first)
            safe_end, safe_depth, previous = match.end(), len(stack), first
        elif first in "]}":
            if not stack:
                return None
            stack.pop()
            safe_end, safe_depth, previous = match.end(), len(stack), first
        elif first in ",:":
            previous = first
        else:
            if match.end() == length:
                break  # a number or literal may be cut short
            safe_end, safe_depth, previous = match.end(), len(stack), "v"
    if not safe_end:
        return None
    closers = "".join("]" if bracket == "[" else "}" for bracket in reversed(stack[:safe_depth]))
    return text[:safe_end] + closers, closers, safe_end


_encode = json.encoder.encode_basestring  # a str as JSON text, non-ASCII kept


def _scalar(value: Any, flatten: bool = False) -> str | None:
    """The JSON text of a leaf, or None for a container."""
    kind = type(value)
    if kind is str:
        return _encode(_flat(value) if flatten else value)
    if kind is int:
        return int.__repr__(value)
    if value is None:
        return "null"
    if kind is bool:
        return "true" if value else "false"
    if kind is Decimal:
        return str(value)
    if kind is float:
        return json.dumps(value)
    if kind is dict or kind is list:
        return None
    return _encode(str(value))


def _render_json(root: Any, request_code: bool, flatten: bool) -> str:
    """The tree printed with an explicit stack; sensitive keys have their value replaced."""
    out: list[str] = []
    work: list[Any] = [(root, 1)]
    push = work.append
    hidden = _encode(REDACTED)
    while work:
        item = work.pop()
        if item.__class__ is str:
            out.append(item)
            continue
        value, depth = item
        if depth > MAX_JSON_DEPTH:
            raise _TooDeep
        if value.__class__ is dict:
            if not value:
                out.append("{}")
                continue
            out.append("{")
            push("}")
            entries = list(value.items())
            for index in range(len(entries) - 1, -1, -1):
                key, val = entries[index]
                prefix = ("," if index else "") + _encode(str(key)) + ":"
                kind = _classify(str(key), request_code)
                if kind == 1:
                    push(prefix + hidden)
                    continue
                leaf = _scalar(val, flatten)
                if kind == 2:
                    if val is None:
                        leaf = "null"
                    elif leaf is None or val.__class__ is bool:
                        leaf = hidden
                    else:
                        leaf = _encode(mask_account(val))
                if leaf is not None:
                    push(prefix + leaf)
                else:
                    push((val, depth + 1))
                    push(prefix)
        else:
            if not value:
                out.append("[]")
                continue
            out.append("[")
            push("]")
            for index in range(len(value) - 1, -1, -1):
                val = value[index]
                leaf = _scalar(val, flatten)
                comma = "," if index else ""
                if leaf is not None:
                    push(comma + leaf)
                else:
                    push((val, depth + 1))
                    if comma:
                        push(comma)
    return "".join(out)


_TEXT_TYPES = (
    "application/x-www-form-urlencoded",
    "application/xml",
    "application/javascript",
)


def _body_kind(content_type: str | None, content: bytes) -> str:
    base = (content_type or "").split(";", 1)[0].strip().lower()
    if base == "application/json" or base.endswith("+json"):
        return "json"
    if base.startswith("text/") or base.endswith("+xml") or base in _TEXT_TYPES:
        return "text"
    if base == "":
        return "binary" if b"\x00" in content[:512] else "text"
    return "binary"


def _mask_body(
    raw: bytes, whole: bool, kind: str, base: str, request_code: bool, deadline: float
) -> tuple[str, str, int]:
    """``raw`` (the whole body, or its first bytes) made safe, as ``(text, closers, used)``:
    ``closers`` are brackets added at the end of the text to close a cut document, ``used`` is how
    many bytes of the body the text stands for."""
    text = raw.decode("utf-8", "replace")
    if base == "application/x-www-form-urlencoded":
        text = unquote_plus(text)
    head = text.lstrip("\ufeff \t\r\n")
    if kind == "json" or head[:1] in ("{", "["):
        if _too_deep(head, deadline):
            raise _TooDeep
        document: str | None = head
        closers, used = "", len(raw)
        if not whole:
            part = _closed_prefix(head, deadline)
            if part is None:
                document = None
            else:
                document, closers, end = part
                used = len(text[: len(text) - len(head) + end].encode("utf-8", "replace"))
        if document is not None:
            try:
                parsed = json.loads(document, parse_float=Decimal)
            except ValueError:
                if _may_hold_secret(head):
                    raise _BrokenJson from None
            else:
                _check(deadline)
                flatten = _ESCAPED_SPACE.search(document) is not None
                rendered = _render_json(parsed, request_code, flatten)
                return redact_text(rendered, deadline), closers, used
    return redact_text(text, deadline), "", len(raw)


def _show(masked: str, closers: str, tail: int) -> str:
    """``masked`` cut to ``MAX_FIELD_BYTES`` bytes at a character boundary. ``closers`` (added to
    close a cut document) are not shown. The cut size counts the bytes left out of ``masked`` and
    ``tail``, the bytes of the body that were never read."""
    raw = masked.encode("utf-8", "replace")
    if closers and masked.endswith(closers):
        raw = raw[: len(raw) - len(closers)]
    if len(raw) <= MAX_FIELD_BYTES:
        return raw.decode("utf-8") + (f" [truncated {tail} bytes]" if tail > 0 else "")
    kept = raw[:MAX_FIELD_BYTES].decode("utf-8", "ignore")
    return f"{kept} [truncated {len(raw) - len(kept.encode('utf-8')) + tail} bytes]"


def _format_body(content: bytes | None, content_type: str | None, request_code: bool) -> str:
    size = len(content) if content else 0
    if not size:
        return "-"
    if size > MAX_INPUT_BYTES:
        return f"[body skipped: {size} bytes]"
    kind = _body_kind(content_type, content)
    if kind == "binary":
        return f"[binary {size} bytes]"
    deadline = time.monotonic() + BUDGET_SECONDS
    base = (content_type or "").split(";", 1)[0].strip().lower()
    for limit in (size,) if size <= WHOLE_BYTES else WINDOW_BYTES:
        whole = limit >= size
        masked, closers, used = _mask_body(
            content[:limit], whole, kind, base, request_code, deadline
        )
        if whole or len(masked) - len(closers) >= MAX_FIELD_BYTES + WINDOW_MARGIN:
            break
    return _show(masked, closers, size - used)


def format_body(
    content: bytes | None, content_type: str | None, *, request_code: bool = False
) -> str:
    """The text to show for a body: masked first, then cut to ``MAX_FIELD_BYTES``. Never raises.
    Above ``WHOLE_BYTES`` only a prefix is read: the cut size then counts the unread bytes as they
    are (the text may be shorter or longer once masked)."""
    try:
        return _format_body(content, content_type, request_code)
    except Exception:  # includes RecursionError, MemoryError and the budget: fail closed
        return BODY_FAILED


def format_query(raw: str | None) -> str:
    """``query=`` value: ``-`` when empty, else the masked query inside double quotes."""
    try:
        if not raw:
            return "-"
        if len(raw) > MAX_INPUT_BYTES:
            return QUERY_FAILED
        deadline = time.monotonic() + BUDGET_SECONDS
        if len(raw) > WHOLE_BYTES:
            return _encode(_redact_long(raw, deadline, MAX_FIELD_BYTES, unquote_plus))
        return _encode(cut(redact_text(unquote_plus(raw), deadline)))
    except Exception:
        return QUERY_FAILED


def _header_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9!#$%&'*+.^_`|~-]", "_", name[:64])


def _header_value(text: str, deadline: float) -> str:
    """The safe text of a header value shown as it is; a very long one by a prefix only."""
    if len(text) > MAX_INPUT_BYTES:
        return REDACTED
    if len(text) > WHOLE_BYTES:
        return _redact_long(text, deadline, MAX_FIELD_BYTES // 2)
    return redact_text(text, deadline)


def format_headers(items: Iterable[tuple[str, str]]) -> str:
    """JSON of the headers: a value is shown only for ``SAFE_HEADERS``; ``Authorization`` shows
    ``Bearer [redacted]``; every other header shows its name and ``[redacted]``."""
    try:
        deadline = time.monotonic() + BUDGET_SECONDS
        slots: dict[str, list[str]] = {}
        for name, value in items:
            label = _header_name(str(name))
            lowered = label.lower()
            text = str(value)
            if lowered == "authorization":
                bearer = text.strip().lower().startswith("bearer")
                shown = "Bearer " + REDACTED if bearer else REDACTED
            elif lowered in SAFE_HEADERS:
                shown = _header_value(text, deadline)
            else:
                shown = REDACTED
            slot = slots.get(lowered)
            if slot is None:
                slots[lowered] = [label, shown]
            elif lowered in SAFE_HEADERS:
                slot[1] += ", " + shown
        ordered = {label: shown for _, (label, shown) in sorted(slots.items())}
        return cut(json.dumps(ordered, separators=(",", ":"), ensure_ascii=True))
    except Exception:
        return HEADERS_FAILED


def format_path(path: str) -> str:
    try:
        text = path.split("?", 1)[0].split("#", 1)[0]
        if len(text) > MAX_INPUT_BYTES:
            return REDACTED
        deadline = time.monotonic() + BUDGET_SECONDS
        if len(text) > WHOLE_BYTES:
            return _redact_long(text, deadline, 1024)
        return cut(redact_text(text, deadline), 1024) or "/"
    except Exception:
        return REDACTED


# -- scope (tags) and the trace of one call ------------------------------------------------

_SCOPE: contextvars.ContextVar[tuple[Any, Any, int] | None] = contextvars.ContextVar(
    "ssi_http_log_scope", default=None
)


@contextmanager
def log_scope(
    *, seg: tuple[int, int] | None = None, file: tuple[int, int] | None = None, attempt: int = 1
) -> Iterator[None]:
    """Tag the calls made inside: ``[seg i/N]``, ``[file k/M]`` and ``try=attempt`` (from 2)."""
    token = _SCOPE.set((seg, file, attempt))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def _pair(label: str, value: Any) -> str:
    try:
        index, total = value
        if isinstance(index, int) and isinstance(total, int):
            return f"[{label} {index}/{total}]"
    except (TypeError, ValueError):
        pass
    return ""


def _kind_name(exc: BaseException) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:64] or "Error"


def _raw_items(headers: Any) -> list[tuple[str, str]]:
    """The headers as sent or received, with their original spelling."""
    return [(name.decode("latin-1"), value.decode("latin-1")) for name, value in headers.raw]


def _field(compute: Any, fallback: Any) -> Any:
    try:
        return compute()
    except Exception:
        return fallback


class HttpTrace:
    """The two lines of one REST call. Built only when DEBUG is on (see ``start``)."""

    def __init__(self, logger: logging.Logger, method: str, path: str) -> None:
        self._logger = logger
        self._method = re.sub(r"[^A-Za-z]", "", str(method).upper())[:10] or "?"
        clean_path = str(path).split("?", 1)[0].split("#", 1)[0]
        lowered = clean_path.lower()
        self._path = format_path(clean_path)
        self._auth = lowered.startswith(AUTH_PATH_PREFIX)
        self._request_code = lowered.startswith(TRADING_PATH_PREFIX)
        scope = _SCOPE.get()
        seg, file, self._base = scope if scope else (None, None, 1)
        self._tag = (_pair("seg", seg) + _pair("file", file)) if scope else ""
        self._calls = 0
        self._try = ""
        self._t0 = time.monotonic()
        self.status = 0
        self.size = 0
        self.error: str | None = None

    def _head(self, arrow: str) -> str:
        return f"{arrow} {self._tag + ' ' if self._tag else ''}{self._method} {self._path}"

    def _emit(self, line: str) -> None:
        try:
            self._logger.debug("%s", line)
        except Exception:  # a logging fault never reaches the caller
            pass

    def _ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def _mark_try(self) -> None:
        self._calls += 1
        number = self._base + self._calls - 1
        self._try = f" try={number}" if number >= 2 else ""

    # -- one REST call
    def sending(self, client: Any, method: str, url: str, **parts: Any) -> None:
        """The request line, printed before the call is sent."""
        try:
            self._mark_try()
            request = _field(lambda: client.build_request(method, url, **parts), None)
            if request is None:
                query, headers, body, size = QUERY_FAILED, HEADERS_FAILED, BODY_FAILED, 0
            else:
                raw_query = request.url.query.decode("ascii", "replace")
                query = _field(lambda: format_query(raw_query), QUERY_FAILED)
                headers = _field(
                    lambda: format_headers(_raw_items(request.headers)), HEADERS_FAILED
                )
                content = _field(lambda: request.content, None)
                size = len(content) if content else 0
                if content is None:
                    body = "[stream]"
                elif self._auth:
                    body = AUTH_BODY if content else "-"
                else:
                    kind = request.headers.get("content-type")
                    body = format_body(content, kind, request_code=self._request_code)
            self._emit(
                f"{self._head('-->')} query={query} headers={headers} body={body} "
                f"size={size}{self._try}"
            )
        except Exception:
            pass
        self._t0 = time.monotonic()

    def received(self, response: Any) -> None:
        """The response line, printed once the body has been read."""
        try:
            status = int(response.status_code)
            ms = self._ms()
            content = _field(lambda: response.content, None)
            size = len(content) if content else 0
            headers = _field(lambda: format_headers(_raw_items(response.headers)), HEADERS_FAILED)
            if content is None:
                body = "[stream]"
            elif self._auth:
                body = AUTH_BODY if content else "-"
            else:
                body = format_body(content, response.headers.get("content-type"))
            self._emit(
                f"{self._head('<--')} status={status} ms={ms} size={size} "
                f"headers={headers} body={body}{self._try}"
            )
        except Exception:
            pass

    def failed(self, exc: BaseException) -> None:
        """The response line of a call that got no answer: the error type only."""
        try:
            self._emit(f"{self._head('<--')} error={_kind_name(exc)} ms={self._ms()}{self._try}")
        except Exception:
            pass

    # -- one file download: metadata only
    def sending_download(self) -> None:
        try:
            self._mark_try()
            self._emit(f"{self._head('-->')}{self._try}")
        except Exception:
            pass
        self._t0 = time.monotonic()

    def plain_answer(self, status: int, size: int) -> None:
        """A download answered with a status other than 200 (its body is not shown)."""
        self.status, self.size = status, size
        self.finish_stream()

    def note_error(self, exc: BaseException) -> None:
        self.error = _kind_name(exc)

    def finish_stream(self) -> None:
        try:
            tail = f" error={self.error}" if self.error else ""
            self._emit(
                f"{self._head('<--')} status={int(self.status)} ms={self._ms()} size={self.size}"
                f"{tail}{self._try}"
            )
        except Exception:
            pass

    def meter(self, chunks: Iterator[bytes]) -> Iterator[bytes]:
        """``chunks`` unchanged, counting the bytes that pass."""
        for chunk in chunks:
            self.size += len(chunk)
            yield chunk

    async def ameter(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            self.size += len(chunk)
            yield chunk


def start(logger: logging.Logger, method: str, path: str) -> HttpTrace | None:
    """A trace for one REST call, or None when the logger is not enabled for DEBUG (then nothing
    else here runs)."""
    try:
        if not logger.isEnabledFor(logging.DEBUG):
            return None
        return HttpTrace(logger, method, path)
    except Exception:
        return None


def start_download(logger: logging.Logger, url: str) -> HttpTrace | None:
    """A trace for one file download; only the method and the path (no query) are ever shown, and
    the path only when it is the known download path (else its last part is hidden)."""
    try:
        if not logger.isEnabledFor(logging.DEBUG):
            return None
        path = urlsplit(url).path
        if path != DOWNLOAD_PATH:
            path = path.rpartition("/")[0] + "/" + REDACTED
        return HttpTrace(logger, "GET", path)
    except Exception:
        return None
