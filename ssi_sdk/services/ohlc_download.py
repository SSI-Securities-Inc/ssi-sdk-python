"""OHLC file download: split a range, ask the server for file links, stream the files to disk.

The server serves OHLC history as Parquet files in two steps: ``GET data/file`` returns one
link per file, then ``GET data/download`` (the link) returns the file. The SDK does both and
hands back only local files: the links and their one-time tokens never leave this module.

Rules implemented here (the reference for the other SDKs, so the steps are kept explicit):
- 1m: files are weekly, so a range is cut into requests of at most two calendar months
  (``to <= from + 2 months``, clamped to month end); 15m: one request; 1d: one request, no dates.
- A file that two neighbouring requests both return is downloaded once.
- Files are returned whole, never trimmed to the range asked (the SDK does not read Parquet).
- Files are written to a temporary ``.part`` file inside ``dest_dir`` and renamed; an existing
  file is kept unless ``overwrite=True``.
- The access token is sent only to a link on the API host (or a host in ``download_hosts``),
  redirects are not followed, and no link or token reaches a log, an error or a result.

The public entry points are the four ``download_ohlc_*`` methods of the market data services;
this module holds the logic they share (sync and async drivers over the same helpers).
"""

from __future__ import annotations

import calendar
import ipaddress
import logging
import os
import re
import secrets
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ssi_sdk.enums import Timeframe
from ssi_sdk.exceptions import (
    APIError,
    AuthenticationError,
    ForbiddenError,
    RateLimitError,
    SSIError,
    ValidationError,
)
from ssi_sdk.models import DownloadLimits, OHLCFile
from ssi_sdk.transport.get_retry import backoff_s
from ssi_sdk.transport.rest_client import (
    DOWNLOAD_DEADLINE_MESSAGE,
    DownloadTransportError,
    _rate_wait,
    _safe_listing_error,
)
from ssi_sdk.utils.http_log import log_scope

logger = logging.getLogger("ssi_sdk.services.ohlc_download")

# Endpoints. ``DOWNLOAD_PATH`` is the only path a link may point at.
EP_DATA_FILE = "/api/v3/data/file"
DOWNLOAD_PATH = "/api/v3/data/download"

# The server answers HTTP 400 with this msg (code 400) when a range has no file: not an error.
NO_DATA_MSG = "No data in requested range"

# Server error codes of the download step.
CODE_TOKEN_DENIED = "403214"  # token wrong, expired or already used
CODE_THROTTLED = "429212"  # too many parallel downloads for this client
CODE_UNAVAILABLE = "503207"  # the server could not check the token (fail closed)

_VN_TZ = timezone(timedelta(hours=7))  # the server reckons "today" in UTC+7

_YMD = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2}")
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SYMBOL = re.compile(r"[A-Za-z0-9]{1,12}")  # ASCII only on purpose: not isalnum(), not \w
_FILE_NAME = re.compile(r"[A-Za-z0-9_.]+")
_LINK_CHARS = re.compile(r"[\x21-\x7e]+")  # printable ASCII, no space or control character
_TOKEN_QUERY = re.compile(r"token=[^&#?\s]{1,2048}")
_DEFAULT_PORTS = {"https": 443, "http": 80}


# -- clock (patched by tests) ------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def today_vn() -> date:
    """Today's date in UTC+7, whatever the machine's own time zone is."""
    return _utc_now().astimezone(_VN_TZ).date()


_monotonic = time.monotonic


def resolve_limits(per_call: object, default: object) -> DownloadLimits:
    """The limits of one call: ``per_call`` when given, else the service default.

    Returns a copy (a later change to the caller's object does not touch a running download).
    Raises ``ValidationError`` when the chosen value is not a ``DownloadLimits``.
    """
    chosen = default if per_call is None else per_call
    if not isinstance(chosen, DownloadLimits):
        raise ValidationError("limits must be a DownloadLimits or None")
    return replace(chosen)


# -- input checks ------------------------------------------------------------


def _shown(value: object) -> str:
    """A value as short printable text for an error message (never a long or raw string)."""
    if isinstance(value, str):
        cut = "..." if len(value) > 32 else ""
        return "'" + re.sub(r"[^ -~]", "?", value[:32]) + cut + "'"
    return f"a {type(value).__name__}"


def _check_timeframe(timeframe: object) -> Timeframe:
    """Only 1m and 15m; 1d is for ``download_ohlc_daily_history``."""
    if not isinstance(timeframe, Timeframe):
        raise ValidationError(f"timeframe must be a Timeframe, got {_shown(timeframe)}")
    if timeframe is Timeframe.DAY_1:
        raise ValidationError(
            "timeframe 1d is not accepted here; use download_ohlc_daily_history for 1d"
        )
    if timeframe not in (Timeframe.MINUTE_1, Timeframe.MINUTE_15):
        raise ValidationError(f"timeframe {timeframe.value} is not supported; use 1m or 15m")
    return timeframe


def _check_symbol(symbol: object) -> str:
    """1-12 ASCII letters/digits; returned upper-cased."""
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValidationError(
            f"symbol must be 1-12 ASCII letters or digits, got {_shown(symbol)}"
        )
    return symbol.upper()


def _parse_ymd(value: object, name: str) -> date:
    """``YYYY/MM/DD`` exactly (ASCII digits, a real day, year 1-9999), as the server demands."""
    if isinstance(value, str) and _YMD.fullmatch(value):
        try:
            return date(int(value[:4]), int(value[5:7]), int(value[8:]))
        except ValueError:
            pass
    raise ValidationError(f"{name} must be a real date formatted YYYY/MM/DD, got {_shown(value)}")


def _check_overwrite(overwrite: object) -> bool:
    if not isinstance(overwrite, bool):
        raise ValidationError(f"overwrite must be a bool, got {_shown(overwrite)}")
    return overwrite


def _check_dest_text(dest_dir: object) -> str:
    """The text of ``dest_dir``: a path that is not blank and has no NUL. Nothing is created."""
    try:
        text = os.fspath(dest_dir)  # type: ignore[arg-type]
    except TypeError:
        text = None
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise ValidationError("dest_dir must be a non-blank path without NUL characters")
    return text


def _prepare_dest_dir(text: str) -> Path:
    """Create ``dest_dir`` when missing and return its canonical path (symlinks resolved)."""
    if os.path.lexists(text) and not os.path.isdir(text):
        raise ValidationError("dest_dir exists and is not a directory")
    try:
        os.makedirs(text, exist_ok=True)
    except OSError as exc:
        raise ValidationError("dest_dir could not be created") from exc
    base = Path(os.path.realpath(text))
    if not base.is_dir() or not os.access(base, os.W_OK | os.X_OK):
        raise ValidationError("dest_dir is not a writable directory")
    return base


# -- range splitting ---------------------------------------------------------


def _add_months(day: date, months: int) -> date:
    """``day`` plus calendar months; a day the target month lacks becomes its last day."""
    index = day.year * 12 + (day.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    if year > 9999:
        return date.max
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def split_range_1m(start: date, end: date, max_requests: int) -> list[tuple[date, date]]:
    """Cut ``[start, end]`` into consecutive, non-overlapping requests the server accepts.

    The server takes ``to <= from + 2 months`` (month end clamped), inclusive. Refuses with
    ``ValidationError`` when more than ``max_requests`` requests would be needed.
    """
    segments: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, _add_months(cursor, 2))
        segments.append((cursor, chunk_end))
        if len(segments) > max_requests:
            raise ValidationError(
                f"the range needs more than {max_requests} requests; use a shorter range"
            )
        cursor = chunk_end + timedelta(days=1)
    return segments


def _period(timeframe: Timeframe, day: date | None) -> tuple[date | None, date | None]:
    """The days a file covers: 1m Monday-Sunday of the week, 15m the month, 1d unbounded."""
    if timeframe is Timeframe.DAY_1 or day is None:
        return None, None
    if timeframe is Timeframe.MINUTE_1:
        first = day - timedelta(days=day.weekday())
        return first, first + timedelta(days=6)
    return day.replace(day=1), day.replace(day=calendar.monthrange(day.year, day.month)[1])


# -- plan (pure, no I/O) -----------------------------------------------------


@dataclass
class _Plan:
    symbol: str
    timeframe: Timeframe
    segments: list[tuple[date | None, date | None]]
    overwrite: bool
    dest_dir: str


def _build_plan(
    symbol: str,
    timeframe: Timeframe,
    start: date | None,
    end: date | None,
    end_name: str,
    dest_dir: object,
    overwrite: object,
    limits: DownloadLimits,
) -> _Plan:
    ow = _check_overwrite(overwrite)
    dest = _check_dest_text(dest_dir)
    limits.validate()
    if start is None or end is None:
        segments: list[tuple[date | None, date | None]] = [(None, None)]
    else:
        if start > end:
            raise ValidationError("from_date must not be after to_date")
        if end > today_vn():
            raise ValidationError(f"{end_name} must not be later than today (UTC+7)")
        if timeframe is Timeframe.MINUTE_1:
            segments = list(split_range_1m(start, end, limits.max_requests))
        else:
            segments = [(start, end)]
    return _Plan(symbol, timeframe, segments, ow, dest)


def plan_by_range(
    symbol: object,
    timeframe: object,
    from_date: object,
    to_date: object,
    dest_dir: object,
    overwrite: object,
    limits: DownloadLimits,
) -> _Plan:
    """Validate a ``by_range`` call and cut it into requests; raises ``ValidationError``."""
    tf = _check_timeframe(timeframe)
    sym = _check_symbol(symbol)
    start = _parse_ymd(from_date, "from_date")
    end = _parse_ymd(to_date, "to_date")
    return _build_plan(sym, tf, start, end, "to_date", dest_dir, overwrite, limits)


def plan_by_date(
    symbol: object,
    timeframe: object,
    day: object,
    dest_dir: object,
    overwrite: object,
    limits: DownloadLimits,
) -> _Plan:
    """``by_date(d)`` is ``by_range(d, d)``."""
    tf = _check_timeframe(timeframe)
    sym = _check_symbol(symbol)
    parsed = _parse_ymd(day, "date")
    return _build_plan(sym, tf, parsed, parsed, "date", dest_dir, overwrite, limits)


def plan_by_year(
    symbol: object,
    timeframe: object,
    year: object,
    dest_dir: object,
    overwrite: object,
    limits: DownloadLimits,
) -> _Plan:
    """``by_year(y)`` is ``by_range(y/01/01, min(y/12/31, today))``; a future year is refused."""
    tf = _check_timeframe(timeframe)
    sym = _check_symbol(symbol)
    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
        shown = str(year)[:32] if isinstance(year, int) and not isinstance(year, bool) else None
        raise ValidationError(
            "year must be an integer between 1 and 9999, got "
            + (shown if shown is not None else _shown(year))
        )
    today = today_vn()
    if year > today.year:
        raise ValidationError("year must not be later than the current year (UTC+7)")
    start = date(year, 1, 1)
    end = min(date(year, 12, 31), today)
    return _build_plan(sym, tf, start, end, "to_date", dest_dir, overwrite, limits)


def plan_daily(
    symbol: object, dest_dir: object, overwrite: object, limits: DownloadLimits
) -> _Plan:
    """The whole 1d history: one request, no dates."""
    sym = _check_symbol(symbol)
    return _build_plan(sym, Timeframe.DAY_1, None, None, "", dest_dir, overwrite, limits)


# -- link check (the access token goes only where this allows) -----------------


def _bad_link() -> APIError:
    # No link, host or token in the message (they are secrets or attacker-chosen).
    return APIError(
        "The server returned a download link that is not allowed (it must be an https link in the "
        "expected form, to the API host or a host listed in download_hosts; http is accepted only "
        "when api_url is http, for local testing); nothing was downloaded from this link"
    )


def _split(url: str):
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        return None
    return parts


def _idna(host: str | None) -> str | None:
    if not host:
        return None
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def validate_link(link: object, api_url: str, extra_hosts: tuple[str, ...] = ()) -> str:
    """Return ``link`` when the access token may be sent to it, else raise ``APIError``.

    All must hold: https (http only when ``api_url`` is http: local dev); no userinfo and no
    fragment; the whole host (compared after IDNA, never by prefix or suffix) is the API host or
    in ``extra_hosts``; the port is the scheme's default (or the API's own port for the API
    host, or the one an ``extra_hosts`` entry names); the path is exactly ``DOWNLOAD_PATH`` and
    the query is exactly one ``token``; an IP literal only when listed in ``extra_hosts``.
    """
    if not isinstance(link, str) or len(link) > 4096 or not _LINK_CHARS.fullmatch(link):
        raise _bad_link()
    parts = _split(link)
    api = _split(api_url) if isinstance(api_url, str) else None
    if parts is None:
        raise _bad_link()
    scheme = parts.scheme
    api_scheme = api.scheme if api is not None else "https"
    if scheme != "https" and not (scheme == "http" and api_scheme == "http"):
        raise _bad_link()
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise _bad_link()
    if parts.fragment or "#" in link or parts.path != DOWNLOAD_PATH:
        raise _bad_link()
    if not _TOKEN_QUERY.fullmatch(parts.query):
        raise _bad_link()
    host = _idna(parts.hostname)
    if host is None:
        raise _bad_link()
    port = parts.port if parts.port is not None else _DEFAULT_PORTS[scheme]

    is_ip = _is_ip(host)
    if api is not None and not is_ip and _idna(api.hostname) == host:
        api_port = api.port if api.port is not None else _DEFAULT_PORTS.get(api_scheme, 443)
        if port in (_DEFAULT_PORTS[scheme], api_port):
            return link
    for entry in extra_hosts:
        listed = _split("//" + entry) if isinstance(entry, str) and entry else None
        if listed is None or _idna(listed.hostname) != host:
            continue
        wanted = listed.port if listed.port is not None else _DEFAULT_PORTS[scheme]
        if port == wanted:
            return link
    raise _bad_link()


# -- one run -----------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    """A file the server listed, checked: its date key, covered period, local name and link."""

    key: str  # the server's ``date`` ("" for 1d)
    period_start: date | None
    period_end: date | None
    name: str
    url: str = field(repr=False)  # holds the token: never printed


def _unexpected() -> APIError:
    return APIError("Unexpected response from the file listing")


def is_no_data(exc: APIError) -> bool:
    """HTTP 400, code 400 and msg exactly ``NO_DATA_MSG``: a range without files, not an error.

    Any other 400 (``Invalid request``, validator codes 400202-400220...) stays an error: it
    means the SDK and the server disagree, and an error is never turned into an empty result.
    """
    if exc.status_code != 400 or str(exc.code) != "400":
        return False
    body = exc.response_body
    msg = body.get("msg") if isinstance(body, dict) else None
    return isinstance(msg, str) and msg.strip() == NO_DATA_MSG


def _ymd(day: date) -> str:
    return f"{day.year:04d}/{day.month:02d}/{day.day:02d}"


class _PartFile:
    """The temporary ``.part`` file of one download, inside ``dest_dir`` (same volume)."""

    def __init__(self, base: Path, name: str) -> None:
        self.size = 0
        self.tmp = base / f".{name}.{secrets.token_hex(8)}.part"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        self._file = None
        try:
            fd = os.open(self.tmp, flags, 0o600)  # create new, fail if present, no symlink
            self._file = os.fdopen(fd, "wb")
        except OSError as exc:
            raise ValidationError("dest_dir is not writable (could not create a file)") from exc

    def write(self, chunk: bytes) -> None:
        try:
            self._file.write(chunk)  # type: ignore[union-attr]
        except OSError as exc:
            raise APIError("Could not write the downloaded file") from exc
        self.size += len(chunk)

    def commit(self, target: Path, overwrite: bool) -> bool:
        """Flush and rename onto ``target``. False when it must not replace an existing file.

        ``overwrite=True`` replaces the entry (a symlink is replaced, not followed). Otherwise a
        file that appeared meanwhile is kept (no clobber) and False is returned.
        """
        try:
            self._file.flush()  # type: ignore[union-attr]
            try:
                os.fsync(self._file.fileno())  # type: ignore[union-attr]
            except OSError:
                pass  # not every file system supports it
            self._file.close()  # type: ignore[union-attr]
            if overwrite:
                os.replace(self.tmp, target)
                return True
            return self._publish_new(target)
        except OSError as exc:
            raise APIError("Could not store the downloaded file") from exc

    def _publish_new(self, target: Path) -> bool:
        try:
            if os.name == "nt":
                os.rename(self.tmp, target)  # fails if the target exists
            else:
                try:
                    os.link(self.tmp, target)  # atomic, fails if the target exists
                except FileExistsError:
                    raise
                except OSError:  # hard links unsupported: check, then rename (tiny race)
                    if os.path.lexists(target):
                        raise FileExistsError from None
                    os.rename(self.tmp, target)
                else:
                    os.unlink(self.tmp)
        except FileExistsError:
            return False
        return True

    def discard(self) -> None:
        """Close and delete the temporary file; never hides the error being raised."""
        try:
            if self._file is not None and not self._file.closed:
                self._file.close()
        except OSError:
            logger.debug("could not close a temporary download file")
        try:
            os.unlink(self.tmp)
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug("could not remove a temporary download file")


class _Run:
    """State of one call: checked listings, de-duplication, file names and results."""

    def __init__(
        self,
        plan: _Plan,
        base: Path,
        limits: DownloadLimits,
        api_url: str,
        extra_hosts: tuple[str, ...],
    ) -> None:
        self.plan = plan
        self.base = base
        self.limits = limits
        self.api_url = api_url
        self.extra_hosts = extra_hosts
        self.seen: set[str] = set()
        self.results: list[OHLCFile] = []
        # Where the run is, for the DEBUG lines of the REST calls: (segment, of), (file, of).
        self.seg: tuple[int, int] | None = None
        self.file_pos: tuple[int, int] | None = None

    def file_params(self, start: date | None, end: date | None) -> dict[str, str]:
        """Query of ``GET data/file``; 1d carries no dates."""
        params = {"symbol": self.plan.symbol, "timeFrame": self.plan.timeframe.value}
        if start is not None and end is not None:
            params["fromDate"] = _ymd(start)
            params["toDate"] = _ymd(end)
        return params

    def _file_day(self, raw: object, start: date | None, end: date | None) -> date | None:
        """The checked ``date`` of a listed file (None for 1d); ``APIError`` when it is off."""
        tf = self.plan.timeframe
        if tf is Timeframe.DAY_1:
            if raw is not None:
                raise _unexpected()
            return None
        if not isinstance(raw, str) or not _ISO.fullmatch(raw):
            raise _unexpected()
        try:
            day = date(int(raw[:4]), int(raw[5:7]), int(raw[8:]))
            first, last = _period(tf, day)
        except (ValueError, OverflowError):
            raise _unexpected() from None
        if tf is Timeframe.MINUTE_15 and day.day != 1:
            raise _unexpected()
        if start is not None and end is not None and (first > end or last < start):
            raise _unexpected()  # the file does not touch the range just asked
        return day

    def _name(self, day: date | None) -> str:
        """Local file name, built here (never from the server's Content-Disposition)."""
        sym = self.plan.symbol
        if self.plan.timeframe is Timeframe.MINUTE_1 and day is not None:
            return f"{sym}_1m_{day.day:02d}{day.month:02d}{day.year:04d}.parquet"
        if self.plan.timeframe is Timeframe.MINUTE_15 and day is not None:
            return f"{sym}_15m_{day.month:02d}{day.year:04d}.parquet"
        return f"{sym}.parquet"

    def parse_files(self, resp: Any, start: date | None, end: date | None) -> list[_Entry]:
        """Check a ``GET data/file`` answer: every date and link, before any is downloaded."""
        if not isinstance(resp, dict) or not isinstance(resp.get("files"), list):
            raise _unexpected()
        entries: list[_Entry] = []
        for item in resp["files"]:
            if not isinstance(item, dict):
                raise _unexpected()
            day = self._file_day(item.get("date"), start, end)
            url = validate_link(item.get("dataLink"), self.api_url, self.extra_hosts)
            first, last = _period(self.plan.timeframe, day)
            name = self._name(day)
            if not _FILE_NAME.fullmatch(name):  # cannot happen; belt and braces
                raise _unexpected()
            entries.append(_Entry(item["date"] if day is not None else "", first, last, name, url))
        entries.sort(key=lambda e: e.key)
        return entries

    def fresh(self, entries: list[_Entry]) -> list[_Entry]:
        """Drop files an earlier request already returned (a week can span two requests)."""
        out = []
        for entry in entries:
            if entry.key not in self.seen:
                self.seen.add(entry.key)
                out.append(entry)
        return out

    def target(self, entry: _Entry) -> Path:
        """Destination path, proven to be directly inside ``base``."""
        path = self.base / entry.name
        if path.parent != self.base or Path(os.path.realpath(path.parent)) != self.base:
            raise APIError("The destination path is outside the destination directory")
        return path

    def record(self, entry: _Entry, size: int, existed: bool) -> None:
        self.results.append(
            OHLCFile(
                path=str(self.target(entry)),
                symbol=self.plan.symbol,
                timeframe=self.plan.timeframe,
                period_start=entry.period_start,
                period_end=entry.period_end,
                size_bytes=size,
                already_existed=existed,
            )
        )

    def inspect_existing(self, entry: _Entry) -> bool:
        """True (and recorded) when the destination holds a regular file: kept, not downloaded.

        A directory, symlink or device there is an error, never silently skipped.
        """
        try:
            st = os.lstat(self.target(entry))
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise APIError("Could not inspect the destination file") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ValidationError(
            f"{entry.name} exists in the destination directory but is not a regular file"
        )
        self.record(entry, st.st_size, True)
        return True

    def open_part(self, entry: _Entry) -> _PartFile:
        path = self.target(entry)  # confinement check before anything is created
        if self.plan.overwrite:  # a directory or device there can never be replaced
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                st = None
            except OSError as exc:
                raise APIError("Could not inspect the destination file") from exc
            if st is not None and not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                raise ValidationError(
                    f"{entry.name} exists in the destination directory but is not a regular file"
                )
        return _PartFile(self.base, entry.name)

    def finish(self, entry: _Entry, part: _PartFile, published: bool) -> None:
        if published:
            self.record(entry, part.size, False)
        elif not self.inspect_existing(entry):  # no-clobber: someone else's file won
            raise APIError("Could not store the downloaded file")

    def results_sorted(self) -> list[OHLCFile]:
        return sorted(self.results, key=lambda f: (f.period_start or date.min, f.path))


# -- retry decision (shared by both drivers) -------------------------------------


@dataclass
class _Tries:
    attempts: int = 0
    relinked: bool = False


def _next_step(exc: BaseException, tries: _Tries, limits: DownloadLimits):
    """``(wait_seconds, new_link)`` for the next try of a file, or None to give up (re-raise).

    403214: one new link for this file. 429212: same link after a wait (the token is not yet
    spent). 503207 and transport failures: a new link after a backoff. Everything else (404214,
    401, other 403, redirects, empty or oversize body, bad date) is final. At most
    ``max_attempts`` tries per file in all. A TLS failure and an expired file deadline are plain
    ``APIError`` (not ``DownloadTransportError``): final, never retried.
    """
    if tries.attempts >= limits.max_attempts:
        return None
    code = str(getattr(exc, "code", None))
    if isinstance(exc, ForbiddenError) and code == CODE_TOKEN_DENIED:
        if tries.relinked:
            return None
        tries.relinked = True
        return 0.0, True
    if isinstance(exc, RateLimitError) and code == CODE_THROTTLED:
        wait = _rate_wait(exc, tries.attempts - 1)
        return None if wait is None else (wait, False)
    if isinstance(exc, DownloadTransportError) or (
        type(exc) is APIError and code == CODE_UNAVAILABLE
    ):
        return backoff_s(tries.attempts), True
    return None


def _scope_of(run: Any, attempt: int):
    """The tags of the DEBUG lines for the REST calls of one try (segment, file, try number)."""
    return log_scope(
        seg=getattr(run, "seg", None), file=getattr(run, "file_pos", None), attempt=attempt
    )


def _hosts_of(rest: Any) -> tuple[str, ...]:
    return tuple(getattr(rest, "download_hosts", ()) or ())


# -- sync driver -----------------------------------------------------------------


def _fetch_one_sync(rest: Any, run: _Run, entry: _Entry) -> None:
    """Download one file with the retry rules; the file ends in ``dest_dir`` or this raises.

    ``file_deadline_s`` is for the whole file, every try and wait together: when it runs out the
    call fails at once (no retry, no new link).
    """
    tries = _Tries()
    url = entry.url
    left = _deadline_left(run.limits, _monotonic())
    while True:
        tries.attempts += 1
        try:
            with _scope_of(run, tries.attempts):
                _stream_to_file_sync(rest, run, entry, url, left)
            return
        except (APIError, AuthenticationError, RateLimitError) as exc:
            step = _next_step(exc, tries, run.limits)
            if step is None:
                raise
            wait, relink = step
        if wait:
            if wait >= left():
                raise APIError(DOWNLOAD_DEADLINE_MESSAGE)
            rest._sleep(wait)
        if relink:
            with _scope_of(run, tries.attempts + 1):
                url = _relink_sync(rest, run, entry)


def _deadline_left(limits: DownloadLimits, started: float) -> Callable[[], float]:
    """Seconds left of the per-file deadline; it also caps each read of the body."""
    return lambda: limits.file_deadline_s - (_monotonic() - started)


def _stream_to_file_sync(
    rest: Any, run: _Run, entry: _Entry, url: str, left: Callable[[], float]
) -> None:
    limits = run.limits
    if left() <= 0:
        raise APIError(DOWNLOAD_DEADLINE_MESSAGE)
    part = run.open_part(entry)
    try:
        with rest.stream_file(url, chunk_size=limits.chunk_size, deadline_left=left) as chunks:
            for chunk in chunks:
                if not chunk:
                    continue
                if part.size + len(chunk) > limits.max_file_bytes:
                    raise APIError("The file is larger than the allowed size; download cancelled")
                part.write(chunk)
                if left() < 0:
                    raise APIError(DOWNLOAD_DEADLINE_MESSAGE)
        if part.size == 0:
            raise APIError("The server sent an empty file")
        published = part.commit(run.target(entry), run.plan.overwrite)
        run.finish(entry, part, published)
    finally:
        part.discard()


def _list_files_sync(rest: Any, params: dict[str, str]) -> Any:
    """``GET data/file``; an error leaves here cleaned (no link, token or raw header in it)."""
    failure: BaseException
    try:
        return rest.get(EP_DATA_FILE, params=params)
    except (SSIError, RecursionError) as exc:
        failure = _safe_listing_error(exc)
    raise failure


def _relink_sync(rest: Any, run: _Run, entry: _Entry) -> str:
    """A fresh link for ONE file: ``data/file`` with from=to=the file's first day (1d: none)."""
    resp = _list_files_sync(rest, run.file_params(entry.period_start, entry.period_start))
    for found in run.parse_files(resp, entry.period_start, entry.period_start):
        if found.key == entry.key:
            return found.url
    raise APIError("The file listing no longer contains the file")


def run_sync(rest: Any, limits: DownloadLimits, plan: _Plan) -> list[OHLCFile]:
    """Execute a plan on a sync REST client; returns the files, oldest period first."""
    base = _prepare_dest_dir(plan.dest_dir)
    run = _Run(plan, base, limits, rest.config.api_url, _hosts_of(rest))
    for number, (start, end) in enumerate(plan.segments, 1):
        run.seg, run.file_pos = (number, len(plan.segments)), None
        try:
            with _scope_of(run, 1):
                resp = _list_files_sync(rest, run.file_params(start, end))
        except APIError as exc:
            if is_no_data(exc):
                continue  # this request has no file; go on with the next
            raise
        entries = run.fresh(run.parse_files(resp, start, end))
        for position, entry in enumerate(entries, 1):
            run.file_pos = (position, len(entries))
            if not plan.overwrite and run.inspect_existing(entry):
                continue  # kept as is: no download, no token
            _fetch_one_sync(rest, run, entry)
    return run.results_sorted()


# -- async driver (same steps, awaited) --------------------------------------------
# File writes stay synchronous: one chunk of at most ``chunk_size`` bytes at a time.


async def _fetch_one_async(rest: Any, run: _Run, entry: _Entry) -> None:
    tries = _Tries()
    url = entry.url
    left = _deadline_left(run.limits, _monotonic())  # one deadline for the whole file
    while True:
        tries.attempts += 1
        try:
            with _scope_of(run, tries.attempts):
                await _stream_to_file_async(rest, run, entry, url, left)
            return
        except (APIError, AuthenticationError, RateLimitError) as exc:
            step = _next_step(exc, tries, run.limits)
            if step is None:
                raise
            wait, relink = step
        if wait:
            if wait >= left():
                raise APIError(DOWNLOAD_DEADLINE_MESSAGE)
            await rest._async_sleep(wait)
        if relink:
            with _scope_of(run, tries.attempts + 1):
                url = await _relink_async(rest, run, entry)


async def _stream_to_file_async(
    rest: Any, run: _Run, entry: _Entry, url: str, left: Callable[[], float]
) -> None:
    limits = run.limits
    if left() <= 0:
        raise APIError(DOWNLOAD_DEADLINE_MESSAGE)
    part = run.open_part(entry)
    try:
        async with rest.stream_file(
            url, chunk_size=limits.chunk_size, deadline_left=left
        ) as chunks:
            async for chunk in chunks:
                if not chunk:
                    continue
                if part.size + len(chunk) > limits.max_file_bytes:
                    raise APIError("The file is larger than the allowed size; download cancelled")
                part.write(chunk)
                if left() < 0:
                    raise APIError(DOWNLOAD_DEADLINE_MESSAGE)
        if part.size == 0:
            raise APIError("The server sent an empty file")
        published = part.commit(run.target(entry), run.plan.overwrite)
        run.finish(entry, part, published)
    finally:
        part.discard()


async def _list_files_async(rest: Any, params: dict[str, str]) -> Any:
    failure: BaseException
    try:
        return await rest.get(EP_DATA_FILE, params=params)
    except (SSIError, RecursionError) as exc:
        failure = _safe_listing_error(exc)
    raise failure


async def _relink_async(rest: Any, run: _Run, entry: _Entry) -> str:
    resp = await _list_files_async(rest, run.file_params(entry.period_start, entry.period_start))
    for found in run.parse_files(resp, entry.period_start, entry.period_start):
        if found.key == entry.key:
            return found.url
    raise APIError("The file listing no longer contains the file")


async def run_async(rest: Any, limits: DownloadLimits, plan: _Plan) -> list[OHLCFile]:
    """Execute a plan on an async REST client; returns the files, oldest period first."""
    base = _prepare_dest_dir(plan.dest_dir)
    run = _Run(plan, base, limits, rest.config.api_url, _hosts_of(rest))
    for number, (start, end) in enumerate(plan.segments, 1):
        run.seg, run.file_pos = (number, len(plan.segments)), None
        try:
            with _scope_of(run, 1):
                resp = await _list_files_async(rest, run.file_params(start, end))
        except APIError as exc:
            if is_no_data(exc):
                continue
            raise
        entries = run.fresh(run.parse_files(resp, start, end))
        for position, entry in enumerate(entries, 1):
            run.file_pos = (position, len(entries))
            if not plan.overwrite and run.inspect_existing(entry):
                continue  # kept as is: no download, no token
            await _fetch_one_async(rest, run, entry)
    return run.results_sorted()

