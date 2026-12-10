"""Market data service (OHLC, Index, Security) — async and sync."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator, Iterator
from datetime import datetime

from ssi_sdk.constant import (
    CORPORATE_ACTIONS_LANGUAGES,
    CORPORATE_ACTIONS_MAX_DAYS,
    CORPORATE_ACTIONS_PAGE_SIZES,
    DEFAULT_PAGE,
    DEFAULT_SIZE,
    EP_DATA_CORPORATE_ACTIONS,
    EP_DATA_INDEX_LIST,
    EP_DATA_INDEX_SUMMARY,
    EP_DATA_MASTER_DATA,
    EP_DATA_OHLC,
    EP_DATA_SECURITIES_BY_BOARD,
    EP_DATA_SECURITIES_SUMMARY,
)
from ssi_sdk.enums import ALLOWED_TIMEFRAMES, Board, Timeframe
from ssi_sdk.exceptions import APIError, ValidationError
from ssi_sdk.models import (
    CorporateAction,
    CorporateActionsRequest,
    MarketIndexes,
    MarketIndexesRequest,
    MarketIndexSummary,
    MarketIndexSummaryRequest,
    MasterData,
    MasterDataRequest,
    OHLCData,
    OHLCFile,
    OHLCRequest,
    SecuritiesInfo,
    SecuritiesInfoRequest,
    SecuritiesSummary,
    SecuritiesSummaryRequest,
)
from ssi_sdk.services.ohlc_download import (
    DownloadLimits,
    plan_by_date,
    plan_by_range,
    plan_by_year,
    plan_daily,
    resolve_limits,
    run_async,
    run_sync,
)
from ssi_sdk.transport.rest_client import AsyncRestClient, RestClient
from ssi_sdk.utils import (
    from_beginning_of_day,
    from_end_of_day,
    is_no_content,
    parse_date_arg,
    pick,
    require_date_range,
    require_exactly_one,
    require_non_empty,
    require_positive,
    require_symbol,
    to_int,
    today_date_str,
)

logger = logging.getLogger("ssi_sdk.services.market_data")


# ── shared logic (no async) ─────────────────────────────────

# Boards the REST data endpoints serve; DERIVATIVES exists only on the stream/master data.
_REST_BOARDS = (Board.HOSE, Board.HNX, Board.UPCOM)

_WEEK_MONTH_REJECTED = (
    "The server does not support the {name} timeframe (error 400210); "
    "request 1d bars and aggregate them client-side instead"
)


def _rows(data, what: str) -> list:
    """Return the rows of a bare-array endpoint.

    The server answers an empty result with HTTP 200 and ``{"code": 204}`` (an object,
    not ``[]``), so that marker maps to an empty list rather than a parse error. A bare
    HTTP 204 reaches this function as ``{}`` (the REST client returns ``{}`` for it) and
    maps to an empty list too; so does an object without a ``data`` key, and
    ``{"data": [...]}`` yields its rows. An object carrying an error ``code`` (anything but
    200/204, compared as a stripped string) raises ``APIError`` even when ``data`` holds a list
    or is empty: an error is never an empty result.
    """
    if isinstance(data, list):
        return data
    if is_no_content(data):
        return []
    if isinstance(data, dict):
        code = data.get("code")
        if code is not None and str(code).strip() not in ("200", "204"):
            # An error code is never a valid result, whatever ``data`` holds (fail closed).
            raise APIError(f"Error code in response while reading {what}", response_body=data)
        rows = data.get("data")
        if isinstance(rows, list):
            return rows
        if rows is None:
            return []
    raise APIError(f"Unexpected response format while reading {what}", response_body=data)


def _data_rows(data, what: str) -> list:
    """Return the ``data`` rows of an enveloped endpoint (``{"data": [...], ...}``).

    The ``{"code": 204}`` marker maps to an empty list, and so does an object without a
    ``data`` key. An object carrying an error ``code`` (anything but 200/204, compared as a
    stripped string) raises ``APIError`` even when ``data`` holds a list or is empty: an
    error is never an empty result. Anything else that is not an object raises ``APIError``.
    """
    if is_no_content(data):
        return []
    if isinstance(data, dict):
        code = data.get("code")
        if code is not None and str(code).strip() not in ("200", "204"):
            # An error code is never a valid result, whatever ``data`` holds (fail closed).
            raise APIError(f"Error code in response while reading {what}", response_body=data)
        rows = data.get("data")
        if rows is None:
            return []
        if isinstance(rows, list):
            return rows
    raise APIError(f"Unexpected response format while reading {what}", response_body=data)


def _pages_count(data) -> int:
    """Total pages of a paginated response (``pagesCount``, falling back to ``pageCount``)."""
    return to_int(pick(data, "pagesCount", "pageCount"), 1) if isinstance(data, dict) else 1


def _rest_board(board: Board | str | None) -> Board | None:
    """Validate a board for a REST data endpoint (HOSE/HNX/UPCOM only)."""
    if board is None:
        return None
    resolved = Board.from_value(board)
    if resolved not in _REST_BOARDS:
        allowed = ", ".join(b.value for b in _REST_BOARDS)
        raise ValidationError(f"board must be one of {allowed}, got '{board}'")
    return resolved


def _check_timeframe(timeframe: Timeframe) -> Timeframe:
    """Reject timeframes the OHLC endpoint does not accept."""
    if timeframe not in ALLOWED_TIMEFRAMES:
        allowed = ", ".join(sorted(t.value for t in ALLOWED_TIMEFRAMES))
        raise ValidationError(f"timeframe {timeframe.value} is not supported; use one of {allowed}")
    return timeframe


def _check_paging(page: int, size: int) -> None:
    """The server validates neither ``pageIndex`` nor ``pageSize``; 0 or negative values give
    undefined results, so refuse them here."""
    require_positive(page, "page")
    require_positive(size, "size")


_INDEX_SUMMARY_DATE = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2}")


def _require_index_summary_date(trading_date: object) -> None:
    """Fail early when ``tradingDate`` is not a real ``yyyy/MM/dd`` date, as the server's
    ``IndexSummaryValidator`` would (it answers 400213): exactly four, two and two ASCII digits,
    a day that exists in that month, year 0001-9999 (``datetime`` takes the same range).

    Not ``parse_date_arg``: ``strptime`` also takes ``2026/1/5`` and non-ASCII digits, which the
    server refuses. The value is echoed only as short printable text.
    """
    if isinstance(trading_date, str) and _INDEX_SUMMARY_DATE.fullmatch(trading_date):
        try:
            datetime(int(trading_date[:4]), int(trading_date[5:7]), int(trading_date[8:]))
            return
        except ValueError:
            pass
    if isinstance(trading_date, str):
        cut = "..." if len(trading_date) > 32 else ""
        shown = "'" + re.sub(r"[^ -~]", "?", trading_date[:32]) + cut + "'"
    else:
        shown = f"a {type(trading_date).__name__}"
    raise ValidationError(f"tradingDate must be formatted YYYY/MM/DD, got {shown}")


def _clamp_future_end(timeframe: Timeframe, from_date: str, to_date: str) -> str:
    """Minute/hour bars: a ``to`` later than today makes the server answer nothing at all (it
    only handles ``to`` before or equal to today), so cut it to the end of today. Daily bars
    are not affected, and a range that starts in the future is left alone (it is empty anyway).
    """
    if timeframe is Timeframe.DAY_1:
        return to_date
    today = datetime.now().date()
    if parse_date_arg(to_date, "to", allow_time=True).date() > today >= parse_date_arg(
        from_date, "from", allow_time=True
    ).date():
        return from_end_of_day()
    return to_date


_DATE_ONLY = re.compile(r"\d{4}[/-]\d{2}[/-]\d{2}")


def _with_time(value: str, time_text: str) -> str:
    """``YYYY/MM/DD`` -> ``YYYY/MM/DD <time_text>``: the OHLC endpoint answers 400213 ("Invalid
    Date/Timestamp Format") to a bare date, so a date alone is completed with a time."""
    text = value.strip()
    if _DATE_ONLY.fullmatch(text):
        return f"{text.replace('-', '/')} {time_text}"
    return value


def _build_ohlc_params(
    symbol: str,
    timeframe: Timeframe,
    from_date: str | None,
    to_date: str | None,
    page: int,
    size: int,
) -> dict:
    """Build the OHLC request query params, applying default date bounds.

    The server accepts exactly one symbol per call and needs a full timestamp: a bare
    ``YYYY/MM/DD`` is completed to ``00:00:00`` (from) / ``23:59:59`` (to).
    """
    require_symbol(symbol, "symbol")
    _check_timeframe(timeframe)
    _check_paging(page, size)
    from_date = from_date or from_beginning_of_day()
    to_date = to_date or from_end_of_day()
    require_date_range(from_date, to_date, allow_time=True)
    from_date = _with_time(from_date, "00:00:00")
    to_date = _with_time(to_date, "23:59:59")
    to_date = _clamp_future_end(timeframe, from_date, to_date)
    return OHLCRequest(
        symbol=symbol,
        from_date=from_date,
        to_date=to_date,
        timeframe=timeframe,
        page=page,
        size=size,
    ).to_dict()


def _parse_ohlc(data: dict) -> list[OHLCData]:
    """Parse the raw OHLC response payload into a list of OHLCData."""
    return OHLCData.from_list(data=_data_rows(data, "OHLC"))


def _build_index_params(board: Board | None) -> dict:
    """Build the market indexes request query params."""
    return MarketIndexesRequest(board=_rest_board(board)).to_dict()


def _parse_indexes(data) -> list[MarketIndexes]:
    """Parse the raw indexes response payload into a list of MarketIndexes."""
    return MarketIndexes.from_list(_rows(data, "indexes"))


def _build_index_summary_params(
    index: str | None,
    board: Board | None,
    trading_date: str | None,
) -> dict:
    """Build the market index summary request query params."""
    return MarketIndexSummaryRequest(
        index=index,
        board=_rest_board(board),
        trading_date=trading_date,
    ).to_dict()


def _parse_index_summary(data) -> list[MarketIndexSummary]:
    """Parse the raw index summary payload into a list of MarketIndexSummary."""
    return MarketIndexSummary.from_list(_rows(data, "index summary"))


def _build_securities_info_params(
    index: str | None,
    board: Board | None,
    symbol: str | None,
) -> dict:
    """Build the securities info request query params."""
    return SecuritiesInfoRequest(index=index, board=_rest_board(board), symbol=symbol).to_dict()


def _parse_securities_info(data) -> list[SecuritiesInfo]:
    """Parse the raw securities info payload into a list of SecuritiesInfo."""
    return SecuritiesInfo.from_list(_rows(data, "securities info"))


def _build_securities_summary_params(
    from_date: str,
    to_date: str,
    symbol: str | None,
    index: str | None,
    page: int,
    size: int,
) -> dict:
    """Build the securities summary request query params.

    Exactly one of ``symbol``/``index`` is required and ``from``/``to`` must be
    ``YYYY/MM/DD`` with ``from <= to``; the server enforces the same, this just fails early.
    """
    require_exactly_one(symbol, index, "symbol", "index")
    require_date_range(from_date, to_date)
    _check_paging(page, size)
    return SecuritiesSummaryRequest(
        symbol=symbol,
        index=index,
        from_date=from_date,
        to_date=to_date,
        page=page,
        size=size,
    ).to_dict()


def _parse_securities_summary(data: dict) -> list[SecuritiesSummary]:
    """Parse the raw securities summary payload into a list of SecuritiesSummary."""
    return SecuritiesSummary.from_list(_data_rows(data, "securities summary"))


def _build_master_data_params(
    from_date: str,
    to_date: str,
    page: int,
    size: int,
) -> dict:
    """Build the master data request query params."""
    require_date_range(from_date, to_date)
    _check_paging(page, size)
    return MasterDataRequest(
        from_date=from_date,
        to_date=to_date,
        page=page,
        size=size,
    ).to_dict()


def _parse_master_data(data: dict) -> list[MasterData]:
    """Parse the raw master data response payload into a list of MasterData."""
    return MasterData.from_list(_data_rows(data, "master data"))


def _master_data_pages_count(data: dict) -> int:
    """Extract the total page count from a raw master data response payload."""
    return _pages_count(data)


def _check_page_size(size: int) -> int:
    """Page size must be positive, or an iterate-until-short-page loop never ends."""
    require_positive(size, "size")
    return size


def _build_corporate_actions_params(
    from_date: str,
    to_date: str,
    symbol: str | None,
    language: str,
    page: int,
    size: int,
) -> dict:
    """Build and validate the corporate actions query params (limits as the server documents them)."""
    require_date_range(from_date, to_date, max_days=CORPORATE_ACTIONS_MAX_DAYS)
    if symbol is not None:
        require_symbol(symbol)
        if len(symbol) > 20:
            raise ValidationError(f"symbol must be at most 20 characters, got {len(symbol)}")
    language = language.strip().lower() if isinstance(language, str) else language
    if language not in CORPORATE_ACTIONS_LANGUAGES:
        raise ValidationError(f"language must be one of {', '.join(CORPORATE_ACTIONS_LANGUAGES)}, got '{language}'")
    require_positive(page, "page")
    if size not in CORPORATE_ACTIONS_PAGE_SIZES:
        raise ValidationError(f"size must be one of {', '.join(map(str, CORPORATE_ACTIONS_PAGE_SIZES))}, got {size}")
    return CorporateActionsRequest(
        from_date=from_date, to_date=to_date, symbol=symbol, language=language, page=page, size=size
    ).to_dict()


def _parse_corporate_actions(data) -> list[CorporateAction]:
    """Parse the raw corporate actions payload into a list of CorporateAction."""
    return CorporateAction.from_list(_data_rows(data, "corporate actions"))


# ── async class ──────────────────────────────────────────────


class AsyncMarketDataService:
    """Async market data: OHLC, index info, security info."""

    def __init__(self, rest_client: AsyncRestClient):
        """Initialize the service with an async REST client."""
        self._rest = rest_client
        # Limits of the OHLC file downloads (file size, time per file, request count, tries).
        self.download_limits = DownloadLimits()

    # -- OHLC internal ------------------------------------------------

    async def _get_ohlc(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str | None = None,
        to_date: str | None = None,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Fetch OHLC bars for a symbol at the given timeframe."""
        params = _build_ohlc_params(symbol, timeframe, from_date, to_date, page, size)
        data = await self._rest.get(EP_DATA_OHLC, params=params)
        return _parse_ohlc(data)

    async def iter_ohlc(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str | None = None,
        to_date: str | None = None,
        size: int = DEFAULT_SIZE,
    ) -> AsyncIterator[OHLCData]:
        """Iterate over every OHLC bar in a range, fetching page after page.

        The OHLC endpoint reports no page count, so paging stops at the first empty or
        short page. Bars arrive in server order: newest first.

        Args:
            symbol: A single ticker symbol, e.g. "VNM".
            timeframe: Bar timeframe (1d, 1m, 3m, 5m, 15m or 1h).
            from_date: Range start; defaults to the start of today.
            to_date: Range end; defaults to the end of today.
            size: Bars requested per page (> 0).
        Yields:
            OHLCData bars.
        Raises:
            ValidationError: On a bad symbol, timeframe, date range or page size.
        """
        _check_page_size(size)
        page = DEFAULT_PAGE
        while True:
            bars = await self._get_ohlc(symbol, timeframe, from_date, to_date, page, size)
            for bar in bars:
                yield bar
            if len(bars) < size:
                return
            page += 1

    async def get_ohlc_all(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str | None = None,
        to_date: str | None = None,
        size: int = DEFAULT_SIZE,
        ascending: bool = False,
    ) -> list[OHLCData]:
        """Fetch every OHLC bar in a range across all pages.

        Args:
            symbol: A single ticker symbol, e.g. "VNM".
            timeframe: Bar timeframe (1d, 1m, 3m, 5m, 15m or 1h).
            from_date: Range start; defaults to the start of today.
            to_date: Range end; defaults to the end of today.
            size: Bars requested per page (> 0).
            ascending: Return oldest first. The server sends newest first.
        Returns:
            All bars in the range.
        Raises:
            ValidationError: On a bad symbol, timeframe, date range or page size.
        """
        bars = [bar async for bar in self.iter_ohlc(symbol, timeframe, from_date, to_date, size)]
        return bars[::-1] if ascending else bars

    # -- OHLC public (all preserved) -----------------------------------

    async def download_ohlc_by_date(
        self,
        symbol: str,
        timeframe: Timeframe,
        date: str,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the OHLC file(s) that cover one day.

        Same as ``download_ohlc_by_range(symbol, timeframe, date, date, dest_dir)``.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            timeframe: ``Timeframe.MINUTE_1`` or ``Timeframe.MINUTE_15``. ``1d`` is refused (use
                ``download_ohlc_daily_history``).
            date: Day, formatted ``YYYY/MM/DD`` exactly; not later than today (UTC+7).
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it; True replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return await run_async(
            self._rest,
            lim,
            plan_by_date(symbol, timeframe, date, dest_dir, overwrite, lim),
        )

    async def download_ohlc_by_range(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str,
        to_date: str,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the OHLC files that cover a date range, as Parquet files on disk.

        The SDK calls ``GET data/file`` for the file list, then ``GET data/download`` for each
        file, one after the other. 1m files are weekly: a long range is cut into requests of at
        most two calendar months, and a week two requests both return is downloaded once. 15m
        files are monthly (one request). Files are written whole: a file covers its full week or
        month, so it can hold days outside the range (each result says which days in
        ``period_start``/``period_end``); the SDK does not read Parquet, so filter them yourself.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            timeframe: ``Timeframe.MINUTE_1`` or ``Timeframe.MINUTE_15``. ``1d`` is refused (use
                ``download_ohlc_daily_history``).
            from_date: First day, ``YYYY/MM/DD`` exactly.
            to_date: Last day, ``YYYY/MM/DD`` exactly; not before ``from_date`` and not later
                than today (UTC+7). A 1m range needing more than 60 requests is refused.
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it (the file of the current week/month may then lack the newest
                data: pass True to refresh it); True replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return await run_async(
            self._rest,
            lim,
            plan_by_range(
                symbol, timeframe, from_date, to_date, dest_dir, overwrite, lim
            ),
        )

    async def download_ohlc_by_year(
        self,
        symbol: str,
        timeframe: Timeframe,
        year: int,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the OHLC files that cover one calendar year.

        Same as ``download_ohlc_by_range`` from ``YYYY/01/01`` to ``YYYY/12/31``; for the current
        year (UTC+7) the end is today. A year with no data returns an empty list.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            timeframe: ``Timeframe.MINUTE_1`` or ``Timeframe.MINUTE_15``. ``1d`` is refused (use
                ``download_ohlc_daily_history``).
            year: Integer 1-9999, not later than the current year (UTC+7). Not a bool or str.
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it; True replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return await run_async(
            self._rest,
            lim,
            plan_by_year(symbol, timeframe, year, dest_dir, overwrite, lim),
        )

    async def download_ohlc_daily_history(
        self,
        symbol: str,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the whole 1d OHLC history of a symbol as one Parquet file.

        One request without dates: the file holds the entire history, so ``period_start`` and
        ``period_end`` of the result are None. The file is named ``<SYMBOL>.parquet``.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it (it may then lack the newest data: pass True to refresh it); True
                replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return await run_async(
            self._rest,
            lim,
            plan_daily(symbol, dest_dir, overwrite, lim),
        )

    async def get_ohlc_1minute(self, symbol: str) -> list[OHLCData]:
        """Get 1-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 1-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return await self._get_ohlc(symbol, Timeframe.MINUTE_1)

    async def get_ohlc_1minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 1-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_ohlc(symbol, Timeframe.MINUTE_1, from_date, to_date, page, size)

    async def get_ohlc_3minute(self, symbol: str) -> list[OHLCData]:
        """Get 3-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 3-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return await self._get_ohlc(symbol, Timeframe.MINUTE_3)

    async def get_ohlc_3minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 3-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 3-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_ohlc(symbol, Timeframe.MINUTE_3, from_date, to_date, page, size)

    async def get_ohlc_5minute(self, symbol: str) -> list[OHLCData]:
        """Get 5-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 5-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return await self._get_ohlc(symbol, Timeframe.MINUTE_5)

    async def get_ohlc_5minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 5-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 5-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_ohlc(symbol, Timeframe.MINUTE_5, from_date, to_date, page, size)

    async def get_ohlc_15minute(self, symbol: str) -> list[OHLCData]:
        """Get 15-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 15-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return await self._get_ohlc(symbol, Timeframe.MINUTE_15)

    async def get_ohlc_15minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 15-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 15-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_ohlc(symbol, Timeframe.MINUTE_15, from_date, to_date, page, size)

    async def get_ohlc_1hour(self, symbol: str) -> list[OHLCData]:
        """Get 1-hour OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 1-hour OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return await self._get_ohlc(symbol, Timeframe.HOUR_1)

    async def get_ohlc_1hour_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 1-hour OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-hour OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_ohlc(symbol, Timeframe.HOUR_1, from_date, to_date, page, size)

    async def get_ohlc_1day_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 1-day OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-day OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_ohlc(symbol, Timeframe.DAY_1, from_date, to_date, page, size)

    async def get_ohlc_1week_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Deprecated: the server does not serve 1-week OHLC bars.

        Always raises ``ValidationError`` (the server answers 400210). Request 1-day bars with
        ``get_ohlc_1day_historical`` and aggregate them client-side.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-week OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        raise ValidationError(_WEEK_MONTH_REJECTED.format(name="1w"))

    async def get_ohlc_1month_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Deprecated: the server does not serve 1-month OHLC bars.

        Always raises ``ValidationError`` (the server answers 400210). Request 1-day bars with
        ``get_ohlc_1day_historical`` and aggregate them client-side.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-month OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        raise ValidationError(_WEEK_MONTH_REJECTED.format(name="1M"))

    # -- Index ---------------------------------------------------------

    async def _get_indexes(self, board: Board | None = None) -> list[MarketIndexes]:
        """Fetch market indexes, optionally filtered by board."""
        params = _build_index_params(board)
        data = await self._rest.get(EP_DATA_INDEX_LIST, params=params)
        return _parse_indexes(data)

    async def get_indexes(self) -> list[MarketIndexes]:
        """Get all market indexes.

        Returns:
            List of market indexes.
        """
        return await self._get_indexes()

    async def get_indexes_by_board(self, board: Board) -> list[MarketIndexes]:
        """Get market indexes for a specific exchange board.

        Args:
            board: Exchange board to filter by.
        Returns:
            List of market indexes on the board.
        Raises:
            ValidationError: If board is empty.
        """
        require_non_empty(board, "board")
        return await self._get_indexes(board=board)

    # -- Index summary -------------------------------------------------

    async def _get_index_summary(
        self,
        index: str | None = None,
        board: Board | None = None,
        trading_date: str | None = None,
    ) -> list[MarketIndexSummary]:
        """Fetch index summaries filtered by index, board, or trading date."""
        params = _build_index_summary_params(index, board, trading_date)
        data = await self._rest.get(EP_DATA_INDEX_SUMMARY, params=params)
        return _parse_index_summary(data)

    async def get_index_summary(self, index: str) -> MarketIndexSummary | None:
        """Get the latest summary for an index.

        Args:
            index: Index code.
        Returns:
            The index summary, or None if not found.
        Raises:
            ValidationError: If index is empty.
        """
        require_non_empty(index, "index")
        result = await self._get_index_summary(index=index)
        return result[0] if result else None

    async def get_index_summary_historical(
        self,
        index: str,
        trading_date: str,
    ) -> MarketIndexSummary | None:
        """Get the summary for an index on a specific trading date.

        Args:
            index: Index code.
            trading_date: Trading date "YYYY/MM/DD".
        Returns:
            The index summary, or None if not found.
        Raises:
            ValidationError: If index or trading_date is empty, or trading_date is not a real
                date in ``YYYY/MM/DD`` form (checked before any request).
        """
        require_non_empty(index, "index")
        require_non_empty(trading_date, "tradingDate")
        _require_index_summary_date(trading_date)
        result = await self._get_index_summary(index=index, trading_date=trading_date)
        return result[0] if result else None

    async def get_board_summary(self, board: Board) -> MarketIndexSummary | None:
        """Get the latest summary for an exchange board.

        Args:
            board: Exchange board.
        Returns:
            The board summary, or None if not found.
        Raises:
            ValidationError: If board is empty.
        """
        require_non_empty(board, "board")
        result = await self._get_index_summary(board=board)
        return result[0] if result else None

    async def get_board_summary_historical(
        self,
        board: Board,
        trading_date: str,
    ) -> MarketIndexSummary | None:
        """Get the summary for an exchange board on a specific trading date.

        Args:
            board: Exchange board.
            trading_date: Trading date "YYYY/MM/DD".
        Returns:
            The board summary, or None if not found.
        Raises:
            ValidationError: If board or trading_date is empty, or trading_date is not a real
                date in ``YYYY/MM/DD`` form (checked before any request).
        """
        require_non_empty(board, "board")
        require_non_empty(trading_date, "tradingDate")
        _require_index_summary_date(trading_date)
        result = await self._get_index_summary(board=board, trading_date=trading_date)
        return result[0] if result else None

    # -- Securities info -----------------------------------------------

    async def _get_securities_info(
        self,
        index: str | None = None,
        board: Board | None = None,
        symbol: str | None = None,
    ) -> list[SecuritiesInfo]:
        """Fetch securities info filtered by index, board, or symbol."""
        params = _build_securities_info_params(index, board, symbol)
        data = await self._rest.get(EP_DATA_SECURITIES_BY_BOARD, params=params)
        return _parse_securities_info(data)

    async def get_securities_info(self, symbol: str) -> SecuritiesInfo | None:
        """Get the info record for a single security.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            The security info, or None if not found.
        Raises:
            ValidationError: If symbol is empty.
        """
        require_non_empty(symbol, "symbol")
        result = await self._get_securities_info(symbol=symbol)
        return result[0] if result else None

    async def get_securities_info_by_index(self, index: str) -> list[SecuritiesInfo]:
        """Get info records for all securities in an index.

        Args:
            index: Index code.
        Returns:
            List of security info records.
        Raises:
            ValidationError: If index is empty.
        """
        require_non_empty(index, "index")
        return await self._get_securities_info(index=index)

    async def get_securities_info_by_board(self, board: Board) -> list[SecuritiesInfo]:
        """Get info records for all securities on an exchange board.

        Args:
            board: Exchange board.
        Returns:
            List of security info records.
        Raises:
            ValidationError: If board is empty.
        """
        require_non_empty(board, "board")
        return await self._get_securities_info(board=board)

    # -- Securities summary --------------------------------------------

    async def _get_securities_summary(
        self,
        from_date: str,
        to_date: str,
        symbol: str | None = None,
        index: str | None = None,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[SecuritiesSummary]:
        """Fetch securities summaries for a date range, filtered by symbol or index."""
        params = _build_securities_summary_params(
            from_date,
            to_date,
            symbol,
            index,
            page,
            size,
        )
        data = await self._rest.get(EP_DATA_SECURITIES_SUMMARY, params=params)
        items = _parse_securities_summary(data)
        pages = _pages_count(data)
        while page < pages and items:
            page += 1
            params = _build_securities_summary_params(
                from_date, to_date, symbol, index, page, size
            )
            data = await self._rest.get(EP_DATA_SECURITIES_SUMMARY, params=params)
            more = _parse_securities_summary(data)
            if not more:
                break
            items.extend(more)
        return items

    async def get_securities_summary(self, symbol: str) -> list[SecuritiesSummary]:
        """Get today's securities summary for a symbol.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of securities summary records for today.
        Raises:
            ValidationError: If symbol is empty.
        """
        require_non_empty(symbol, "symbol")
        return await self._get_securities_summary(
            symbol=symbol,
            from_date=today_date_str(),
            to_date=today_date_str(),
        )

    async def get_securities_summary_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
    ) -> list[SecuritiesSummary]:
        """Get the securities summary for a symbol between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
        Returns:
            List of securities summary records.
        Raises:
            ValidationError: If symbol, from_date, or to_date is empty.
        """
        require_non_empty(symbol, "symbol")
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_securities_summary(
            symbol=symbol,
            from_date=from_date,
            to_date=to_date,
        )

    async def get_securities_summary_by_index(self, index: str) -> list[SecuritiesSummary]:
        """Get today's securities summary for all members of an index.

        Args:
            index: Index code.
        Returns:
            List of securities summary records for today.
        Raises:
            ValidationError: If index is empty.
        """
        require_non_empty(index, "index")
        return await self._get_securities_summary(
            index=index,
            from_date=today_date_str(),
            to_date=today_date_str(),
        )

    async def get_securities_summary_by_index_historical(
        self,
        index: str,
        from_date: str,
        to_date: str,
    ) -> list[SecuritiesSummary]:
        """Get the securities summary for index members between two dates.

        Args:
            index: Index code.
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
        Returns:
            List of securities summary records.
        Raises:
            ValidationError: If index, from_date, or to_date is empty.
        """
        require_non_empty(index, "index")
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_securities_summary(
            index=index,
            from_date=from_date,
            to_date=to_date,
        )

    # -- Master data -----------------------------------------------------

    async def _get_master_data(self, from_date: str, to_date: str) -> list[MasterData]:
        """Fetch every page of master data for a date range and return the combined list."""
        page = DEFAULT_PAGE
        items: list[MasterData] = []
        while True:
            params = _build_master_data_params(from_date, to_date, page, DEFAULT_SIZE)
            data = await self._rest.get(EP_DATA_MASTER_DATA, params=params)
            items.extend(_parse_master_data(data))
            if page >= _master_data_pages_count(data):
                break
            page += 1
        return items

    async def get_master_data(self) -> list[MasterData]:
        """Get today's reference price data (ceiling/floor/reference) for all symbols.

        The API paginates this endpoint — this method fetches every page
        internally and returns the combined list, so callers don't need to
        deal with page/size themselves.

        Returns:
            List of today's reference price records.
        """
        today = today_date_str()
        return await self._get_master_data(today, today)

    async def get_master_data_historical(
        self, from_date: str, to_date: str
    ) -> list[MasterData]:
        """Get reference price data (ceiling/floor/reference) for all symbols.

        The API paginates this endpoint — this method fetches every page
        internally and returns the combined list, so callers don't need to
        deal with page/size themselves.

        Args:
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
        Returns:
            List of reference price records in the date range.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return await self._get_master_data(from_date, to_date)

    # -- Corporate actions -----------------------------------------------

    async def _get_corporate_actions(
        self, from_date: str, to_date: str, symbol: str | None, language: str
    ) -> list[CorporateAction]:
        """Fetch every page of corporate actions for a date range and return the combined list."""
        page = DEFAULT_PAGE
        items: list[CorporateAction] = []
        while True:
            params = _build_corporate_actions_params(
                from_date, to_date, symbol, language, page, max(CORPORATE_ACTIONS_PAGE_SIZES)
            )
            data = await self._rest.get(EP_DATA_CORPORATE_ACTIONS, params=params)
            items.extend(_parse_corporate_actions(data))
            if page >= _pages_count(data):
                break
            page += 1
        return items

    async def get_corporate_actions(self, symbol: str | None = None, language: str = "vn") -> list[CorporateAction]:
        """Get today's corporate actions (dividends, bonus shares, rights issues, ...).

        The API paginates this endpoint; this method fetches every page internally.

        Args:
            symbol: One ticker symbol, or ``None`` for every security.
            language: ``"vn"`` (default) or ``"en"``.
        Returns:
            List of corporate actions whose date range is today.
        Raises:
            ValidationError: If symbol or language is not valid.
        """
        today = today_date_str()
        return await self._get_corporate_actions(today, today, symbol, language)

    async def get_corporate_actions_historical(
        self, from_date: str, to_date: str, symbol: str | None = None, language: str = "vn"
    ) -> list[CorporateAction]:
        """Get corporate actions in a past date range.

        The API paginates this endpoint; this method fetches every page internally.

        Args:
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD"; at most 5 days after ``from_date``.
            symbol: One ticker symbol, or ``None`` for every security.
            language: ``"vn"`` (default) or ``"en"``.
        Returns:
            List of corporate actions in the date range.
        Raises:
            ValidationError: If a date is malformed, from_date is after to_date, the range is over
                5 days, or symbol / language is not valid.
        """
        return await self._get_corporate_actions(from_date, to_date, symbol, language)


# ── sync class ───────────────────────────────────────────────


class MarketDataService:
    """Synchronous market data: OHLC, index info, security info."""

    def __init__(self, rest_client: RestClient):
        """Initialize the service with a synchronous REST client."""
        self._rest = rest_client
        # Limits of the OHLC file downloads (file size, time per file, request count, tries).
        self.download_limits = DownloadLimits()

    # -- OHLC internal ------------------------------------------------

    def _get_ohlc(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str | None = None,
        to_date: str | None = None,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Fetch OHLC bars for a symbol at the given timeframe."""
        params = _build_ohlc_params(symbol, timeframe, from_date, to_date, page, size)
        data = self._rest.get(EP_DATA_OHLC, params=params)
        return _parse_ohlc(data)

    def iter_ohlc(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str | None = None,
        to_date: str | None = None,
        size: int = DEFAULT_SIZE,
    ) -> Iterator[OHLCData]:
        """Iterate over every OHLC bar in a range, fetching page after page.

        The OHLC endpoint reports no page count, so paging stops at the first empty or
        short page. Bars arrive in server order: newest first.

        Args:
            symbol: A single ticker symbol, e.g. "VNM".
            timeframe: Bar timeframe (1d, 1m, 3m, 5m, 15m or 1h).
            from_date: Range start; defaults to the start of today.
            to_date: Range end; defaults to the end of today.
            size: Bars requested per page (> 0).
        Yields:
            OHLCData bars.
        Raises:
            ValidationError: On a bad symbol, timeframe, date range or page size.
        """
        _check_page_size(size)
        page = DEFAULT_PAGE
        while True:
            bars = self._get_ohlc(symbol, timeframe, from_date, to_date, page, size)
            for bar in bars:
                yield bar
            if len(bars) < size:
                return
            page += 1

    def get_ohlc_all(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str | None = None,
        to_date: str | None = None,
        size: int = DEFAULT_SIZE,
        ascending: bool = False,
    ) -> list[OHLCData]:
        """Fetch every OHLC bar in a range across all pages.

        Args:
            symbol: A single ticker symbol, e.g. "VNM".
            timeframe: Bar timeframe (1d, 1m, 3m, 5m, 15m or 1h).
            from_date: Range start; defaults to the start of today.
            to_date: Range end; defaults to the end of today.
            size: Bars requested per page (> 0).
            ascending: Return oldest first. The server sends newest first.
        Returns:
            All bars in the range.
        Raises:
            ValidationError: On a bad symbol, timeframe, date range or page size.
        """
        bars = [bar for bar in self.iter_ohlc(symbol, timeframe, from_date, to_date, size)]
        return bars[::-1] if ascending else bars

    # -- OHLC public (all preserved) -----------------------------------

    def download_ohlc_by_date(
        self,
        symbol: str,
        timeframe: Timeframe,
        date: str,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the OHLC file(s) that cover one day.

        Same as ``download_ohlc_by_range(symbol, timeframe, date, date, dest_dir)``.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            timeframe: ``Timeframe.MINUTE_1`` or ``Timeframe.MINUTE_15``. ``1d`` is refused (use
                ``download_ohlc_daily_history``).
            date: Day, formatted ``YYYY/MM/DD`` exactly; not later than today (UTC+7).
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it; True replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return run_sync(
            self._rest,
            lim,
            plan_by_date(symbol, timeframe, date, dest_dir, overwrite, lim),
        )

    def download_ohlc_by_range(
        self,
        symbol: str,
        timeframe: Timeframe,
        from_date: str,
        to_date: str,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the OHLC files that cover a date range, as Parquet files on disk.

        The SDK calls ``GET data/file`` for the file list, then ``GET data/download`` for each
        file, one after the other. 1m files are weekly: a long range is cut into requests of at
        most two calendar months, and a week two requests both return is downloaded once. 15m
        files are monthly (one request). Files are written whole: a file covers its full week or
        month, so it can hold days outside the range (each result says which days in
        ``period_start``/``period_end``); the SDK does not read Parquet, so filter them yourself.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            timeframe: ``Timeframe.MINUTE_1`` or ``Timeframe.MINUTE_15``. ``1d`` is refused (use
                ``download_ohlc_daily_history``).
            from_date: First day, ``YYYY/MM/DD`` exactly.
            to_date: Last day, ``YYYY/MM/DD`` exactly; not before ``from_date`` and not later
                than today (UTC+7). A 1m range needing more than 60 requests is refused.
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it (the file of the current week/month may then lack the newest
                data: pass True to refresh it); True replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return run_sync(
            self._rest,
            lim,
            plan_by_range(
                symbol, timeframe, from_date, to_date, dest_dir, overwrite, lim
            ),
        )

    def download_ohlc_by_year(
        self,
        symbol: str,
        timeframe: Timeframe,
        year: int,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the OHLC files that cover one calendar year.

        Same as ``download_ohlc_by_range`` from ``YYYY/01/01`` to ``YYYY/12/31``; for the current
        year (UTC+7) the end is today. A year with no data returns an empty list.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            timeframe: ``Timeframe.MINUTE_1`` or ``Timeframe.MINUTE_15``. ``1d`` is refused (use
                ``download_ohlc_daily_history``).
            year: Integer 1-9999, not later than the current year (UTC+7). Not a bool or str.
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it; True replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return run_sync(
            self._rest,
            lim,
            plan_by_year(symbol, timeframe, year, dest_dir, overwrite, lim),
        )

    def download_ohlc_daily_history(
        self,
        symbol: str,
        dest_dir: str | os.PathLike[str],
        *,
        overwrite: bool = False,
        limits: DownloadLimits | None = None,
    ) -> list[OHLCFile]:
        """Download the whole 1d OHLC history of a symbol as one Parquet file.

        One request without dates: the file holds the entire history, so ``period_start`` and
        ``period_end`` of the result are None. The file is named ``<SYMBOL>.parquet``.

        Args:
            symbol: Ticker symbol, 1-12 ASCII letters or digits (sent upper-case), e.g. "VNM".
            dest_dir: Directory to write into; created when missing.
            overwrite: Keyword only. False (default) keeps a file already on disk and does not
                download it (it may then lack the newest data: pass True to refresh it); True
                replaces it.
            limits: Keyword only. ``DownloadLimits`` for this call (file size, requests, time
                per file, all tries together); None (default) uses ``download_limits``.

        Returns:
            One ``OHLCFile`` per file (path, symbol, timeframe, period, size, already_existed),
            oldest period first; an empty list when the server has no data. No link or token.
        Raises:
            ValidationError: On a bad symbol, timeframe, date, year, ``dest_dir``, ``overwrite`` or
                ``limits`` (nothing is sent), or when ``dest_dir`` cannot be created or written to
                or the target is not a regular file.
            APIError: On a server error, an unexpected answer, a download link that is not
                allowed, an empty or oversize file or a failed transfer; AuthenticationError,
                ForbiddenError or RateLimitError as the server answers. A failure stops the call;
                files already finished stay, and a rerun with ``overwrite=False`` skips them.
        """
        lim = resolve_limits(limits, self.download_limits)
        return run_sync(
            self._rest,
            lim,
            plan_daily(symbol, dest_dir, overwrite, lim),
        )

    def get_ohlc_1minute(self, symbol: str) -> list[OHLCData]:
        """Get 1-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 1-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return self._get_ohlc(symbol, Timeframe.MINUTE_1)

    def get_ohlc_1minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 1-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_ohlc(symbol, Timeframe.MINUTE_1, from_date, to_date, page, size)

    def get_ohlc_3minute(self, symbol: str) -> list[OHLCData]:
        """Get 3-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 3-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return self._get_ohlc(symbol, Timeframe.MINUTE_3)

    def get_ohlc_3minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 3-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 3-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_ohlc(symbol, Timeframe.MINUTE_3, from_date, to_date, page, size)

    def get_ohlc_5minute(self, symbol: str) -> list[OHLCData]:
        """Get 5-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 5-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return self._get_ohlc(symbol, Timeframe.MINUTE_5)

    def get_ohlc_5minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 5-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 5-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_ohlc(symbol, Timeframe.MINUTE_5, from_date, to_date, page, size)

    def get_ohlc_15minute(self, symbol: str) -> list[OHLCData]:
        """Get 15-minute OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 15-minute OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return self._get_ohlc(symbol, Timeframe.MINUTE_15)

    def get_ohlc_15minute_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 15-minute OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 15-minute OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_ohlc(symbol, Timeframe.MINUTE_15, from_date, to_date, page, size)

    def get_ohlc_1hour(self, symbol: str) -> list[OHLCData]:
        """Get 1-hour OHLC bars for the latest trading day.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of 1-hour OHLC bars.
        Raises:
            ValidationError: If symbol is empty.
        """
        return self._get_ohlc(symbol, Timeframe.HOUR_1)

    def get_ohlc_1hour_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 1-hour OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-hour OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_ohlc(symbol, Timeframe.HOUR_1, from_date, to_date, page, size)

    def get_ohlc_1day_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Get 1-day OHLC bars between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-day OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_ohlc(symbol, Timeframe.DAY_1, from_date, to_date, page, size)

    def get_ohlc_1week_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Deprecated: the server does not serve 1-week OHLC bars.

        Always raises ``ValidationError`` (the server answers 400210). Request 1-day bars with
        ``get_ohlc_1day_historical`` and aggregate them client-side.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-week OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        raise ValidationError(_WEEK_MONTH_REJECTED.format(name="1w"))

    def get_ohlc_1month_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[OHLCData]:
        """Deprecated: the server does not serve 1-month OHLC bars.

        Always raises ``ValidationError`` (the server answers 400210). Request 1-day bars with
        ``get_ohlc_1day_historical`` and aggregate them client-side.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
            page: 1-based page number for pagination.
            size: Number of bars per page.
        Returns:
            List of 1-month OHLC bars.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        raise ValidationError(_WEEK_MONTH_REJECTED.format(name="1M"))

    # -- Index ---------------------------------------------------------

    def _get_indexes(self, board: Board | None = None) -> list[MarketIndexes]:
        """Fetch market indexes, optionally filtered by board."""
        params = _build_index_params(board)
        data = self._rest.get(EP_DATA_INDEX_LIST, params=params)
        return _parse_indexes(data)

    def get_indexes(self) -> list[MarketIndexes]:
        """Get all market indexes.

        Returns:
            List of market indexes.
        """
        return self._get_indexes()

    def get_indexes_by_board(self, board: Board) -> list[MarketIndexes]:
        """Get market indexes for a specific exchange board.

        Args:
            board: Exchange board to filter by.
        Returns:
            List of market indexes on the board.
        Raises:
            ValidationError: If board is empty.
        """
        require_non_empty(board, "board")
        return self._get_indexes(board=board)

    # -- Index summary -------------------------------------------------

    def _get_index_summary(
        self,
        index: str | None = None,
        board: Board | None = None,
        trading_date: str | None = None,
    ) -> list[MarketIndexSummary]:
        """Fetch index summaries filtered by index, board, or trading date."""
        params = _build_index_summary_params(index, board, trading_date)
        data = self._rest.get(EP_DATA_INDEX_SUMMARY, params=params)
        return _parse_index_summary(data)

    def get_index_summary(self, index: str) -> MarketIndexSummary | None:
        """Get the latest summary for an index.

        Args:
            index: Index code.
        Returns:
            The index summary, or None if not found.
        Raises:
            ValidationError: If index is empty.
        """
        require_non_empty(index, "index")
        result = self._get_index_summary(index=index)
        return result[0] if result else None

    def get_index_summary_historical(
        self,
        index: str,
        trading_date: str,
    ) -> MarketIndexSummary | None:
        """Get the summary for an index on a specific trading date.

        Args:
            index: Index code.
            trading_date: Trading date "YYYY/MM/DD".
        Returns:
            The index summary, or None if not found.
        Raises:
            ValidationError: If index or trading_date is empty, or trading_date is not a real
                date in ``YYYY/MM/DD`` form (checked before any request).
        """
        require_non_empty(index, "index")
        require_non_empty(trading_date, "tradingDate")
        _require_index_summary_date(trading_date)
        result = self._get_index_summary(index=index, trading_date=trading_date)
        return result[0] if result else None

    def get_board_summary(self, board: Board) -> MarketIndexSummary | None:
        """Get the latest summary for an exchange board.

        Args:
            board: Exchange board.
        Returns:
            The board summary, or None if not found.
        Raises:
            ValidationError: If board is empty.
        """
        require_non_empty(board, "board")
        result = self._get_index_summary(board=board)
        return result[0] if result else None

    def get_board_summary_historical(
        self,
        board: Board,
        trading_date: str,
    ) -> MarketIndexSummary | None:
        """Get the summary for an exchange board on a specific trading date.

        Args:
            board: Exchange board.
            trading_date: Trading date "YYYY/MM/DD".
        Returns:
            The board summary, or None if not found.
        Raises:
            ValidationError: If board or trading_date is empty, or trading_date is not a real
                date in ``YYYY/MM/DD`` form (checked before any request).
        """
        require_non_empty(board, "board")
        require_non_empty(trading_date, "tradingDate")
        _require_index_summary_date(trading_date)
        result = self._get_index_summary(board=board, trading_date=trading_date)
        return result[0] if result else None

    # -- Securities info -----------------------------------------------

    def _get_securities_info(
        self,
        index: str | None = None,
        board: Board | None = None,
        symbol: str | None = None,
    ) -> list[SecuritiesInfo]:
        """Fetch securities info filtered by index, board, or symbol."""
        params = _build_securities_info_params(index, board, symbol)
        data = self._rest.get(EP_DATA_SECURITIES_BY_BOARD, params=params)
        return _parse_securities_info(data)

    def get_securities_info(self, symbol: str) -> SecuritiesInfo | None:
        """Get the info record for a single security.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            The security info, or None if not found.
        Raises:
            ValidationError: If symbol is empty.
        """
        require_non_empty(symbol, "symbol")
        result = self._get_securities_info(symbol=symbol)
        return result[0] if result else None

    def get_securities_info_by_index(self, index: str) -> list[SecuritiesInfo]:
        """Get info records for all securities in an index.

        Args:
            index: Index code.
        Returns:
            List of security info records.
        Raises:
            ValidationError: If index is empty.
        """
        require_non_empty(index, "index")
        return self._get_securities_info(index=index)

    def get_securities_info_by_board(self, board: Board) -> list[SecuritiesInfo]:
        """Get info records for all securities on an exchange board.

        Args:
            board: Exchange board.
        Returns:
            List of security info records.
        Raises:
            ValidationError: If board is empty.
        """
        require_non_empty(board, "board")
        return self._get_securities_info(board=board)

    # -- Securities summary --------------------------------------------

    def _get_securities_summary(
        self,
        from_date: str,
        to_date: str,
        symbol: str | None = None,
        index: str | None = None,
        page: int = DEFAULT_PAGE,
        size: int = DEFAULT_SIZE,
    ) -> list[SecuritiesSummary]:
        """Fetch securities summaries for a date range, filtered by symbol or index."""
        params = _build_securities_summary_params(
            from_date,
            to_date,
            symbol,
            index,
            page,
            size,
        )
        data = self._rest.get(EP_DATA_SECURITIES_SUMMARY, params=params)
        items = _parse_securities_summary(data)
        pages = _pages_count(data)
        while page < pages and items:
            page += 1
            params = _build_securities_summary_params(
                from_date, to_date, symbol, index, page, size
            )
            data = self._rest.get(EP_DATA_SECURITIES_SUMMARY, params=params)
            more = _parse_securities_summary(data)
            if not more:
                break
            items.extend(more)
        return items

    def get_securities_summary(self, symbol: str) -> list[SecuritiesSummary]:
        """Get today's securities summary for a symbol.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
        Returns:
            List of securities summary records for today.
        Raises:
            ValidationError: If symbol is empty.
        """
        require_non_empty(symbol, "symbol")
        return self._get_securities_summary(
            symbol=symbol,
            from_date=today_date_str(),
            to_date=today_date_str(),
        )

    def get_securities_summary_historical(
        self,
        symbol: str,
        from_date: str,
        to_date: str,
    ) -> list[SecuritiesSummary]:
        """Get the securities summary for a symbol between two dates.

        Args:
            symbol: Ticker symbol, e.g. "VNM".
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
        Returns:
            List of securities summary records.
        Raises:
            ValidationError: If symbol, from_date, or to_date is empty.
        """
        require_non_empty(symbol, "symbol")
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_securities_summary(
            symbol=symbol,
            from_date=from_date,
            to_date=to_date,
        )

    def get_securities_summary_by_index(self, index: str) -> list[SecuritiesSummary]:
        """Get today's securities summary for all members of an index.

        Args:
            index: Index code.
        Returns:
            List of securities summary records for today.
        Raises:
            ValidationError: If index is empty.
        """
        require_non_empty(index, "index")
        return self._get_securities_summary(
            index=index,
            from_date=today_date_str(),
            to_date=today_date_str(),
        )

    def get_securities_summary_by_index_historical(
        self,
        index: str,
        from_date: str,
        to_date: str,
    ) -> list[SecuritiesSummary]:
        """Get the securities summary for index members between two dates.

        Args:
            index: Index code.
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
        Returns:
            List of securities summary records.
        Raises:
            ValidationError: If index, from_date, or to_date is empty.
        """
        require_non_empty(index, "index")
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_securities_summary(
            index=index,
            from_date=from_date,
            to_date=to_date,
        )

    # -- Master data -----------------------------------------------------

    def _get_master_data(self, from_date: str, to_date: str) -> list[MasterData]:
        """Fetch every page of master data for a date range and return the combined list."""
        page = DEFAULT_PAGE
        items: list[MasterData] = []
        while True:
            params = _build_master_data_params(from_date, to_date, page, DEFAULT_SIZE)
            data = self._rest.get(EP_DATA_MASTER_DATA, params=params)
            items.extend(_parse_master_data(data))
            if page >= _master_data_pages_count(data):
                break
            page += 1
        return items

    def get_master_data(self) -> list[MasterData]:
        """Get today's reference price data (ceiling/floor/reference) for all symbols.

        The API paginates this endpoint — this method fetches every page
        internally and returns the combined list, so callers don't need to
        deal with page/size themselves.

        Returns:
            List of today's reference price records.
        """
        today = today_date_str()
        return self._get_master_data(today, today)

    def get_master_data_historical(self, from_date: str, to_date: str) -> list[MasterData]:
        """Get reference price data (ceiling/floor/reference) for all symbols.

        The API paginates this endpoint — this method fetches every page
        internally and returns the combined list, so callers don't need to
        deal with page/size themselves.

        Args:
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD".
        Returns:
            List of reference price records in the date range.
        Raises:
            ValidationError: If from_date or to_date is empty.
        """
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_master_data(from_date, to_date)

    # -- Corporate actions -----------------------------------------------

    def _get_corporate_actions(
        self, from_date: str, to_date: str, symbol: str | None, language: str
    ) -> list[CorporateAction]:
        """Fetch every page of corporate actions for a date range and return the combined list."""
        page = DEFAULT_PAGE
        items: list[CorporateAction] = []
        while True:
            params = _build_corporate_actions_params(
                from_date, to_date, symbol, language, page, max(CORPORATE_ACTIONS_PAGE_SIZES)
            )
            data = self._rest.get(EP_DATA_CORPORATE_ACTIONS, params=params)
            items.extend(_parse_corporate_actions(data))
            if page >= _pages_count(data):
                break
            page += 1
        return items

    def get_corporate_actions(self, symbol: str | None = None, language: str = "vn") -> list[CorporateAction]:
        """Get today's corporate actions (dividends, bonus shares, rights issues, ...).

        The API paginates this endpoint; this method fetches every page internally.

        Args:
            symbol: One ticker symbol, or ``None`` for every security.
            language: ``"vn"`` (default) or ``"en"``.
        Returns:
            List of corporate actions whose date range is today.
        Raises:
            ValidationError: If symbol or language is not valid.
        """
        today = today_date_str()
        return self._get_corporate_actions(today, today, symbol, language)

    def get_corporate_actions_historical(
        self, from_date: str, to_date: str, symbol: str | None = None, language: str = "vn"
    ) -> list[CorporateAction]:
        """Get corporate actions in a past date range.

        The API paginates this endpoint; this method fetches every page internally.

        Args:
            from_date: Start date "YYYY/MM/DD".
            to_date: End date "YYYY/MM/DD"; at most 5 days after ``from_date``.
            symbol: One ticker symbol, or ``None`` for every security.
            language: ``"vn"`` (default) or ``"en"``.
        Returns:
            List of corporate actions in the date range.
        Raises:
            ValidationError: If a date is malformed, from_date is after to_date, the range is over
                5 days, or symbol / language is not valid.
        """
        return self._get_corporate_actions(from_date, to_date, symbol, language)
