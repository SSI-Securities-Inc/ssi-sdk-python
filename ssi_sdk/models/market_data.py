"""Market data models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ssi_sdk.constant import DEFAULT_PAGE, DEFAULT_SIZE
from ssi_sdk.enums import Board, Timeframe
from ssi_sdk.exceptions import ValidationError
from ssi_sdk.utils import to_float, to_int, to_number, to_opt_float, to_opt_int


def _to_board(raw: Any) -> Board | str | None:
    """Parse a board leniently: known value -> ``Board``, unknown -> raw string, empty -> None."""
    if raw is None or raw == "":
        return None
    return Board.from_value(raw) or str(raw)


def _text(value: Any) -> str:
    """Server text field -> str; a missing or null field becomes ``""``."""
    return "" if value is None else str(value)


def _blank_to_none(value: Any) -> Any:
    """Map the server's empty-string "no value" marker to None."""
    return None if value is None or (isinstance(value, str) and not value.strip()) else value


def _raw_text(value: Any) -> str:
    """The exact text of a numeric field as the server sent it, for the ``*_raw`` fields.

    A string is returned unchanged (the server sends decimals as strings, for example
    ``"12345678901234567.89"``). A JSON number gives its own text: an ``int`` its exact digits,
    a ``float`` its ``repr`` (digits the parser already dropped cannot be recovered). Missing,
    ``None``, ``bool``, non-finite, list and dict values give ``""``.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value) if value == value and value not in (float("inf"), float("-inf")) else ""
    return ""


@dataclass
class DownloadDataRequest:
    """Bulk download data request.

    Deprecated and unused. File downloads go through the ``download_ohlc_by_*`` methods, which
    return ``OHLCFile`` results. Do not build on this model.
    """

    symbol: str = ""
    timeframe: Timeframe = Timeframe.DAY_1

    def to_dict(self) -> dict:
        """Convert the request to an API payload with camelCase keys.

        Returns:
            Dictionary with ``symbol`` and ``timeFrame`` keys for the API request.
        """
        return {
            "symbol": self.symbol,
            "timeFrame": self.timeframe.value,
        }


@dataclass
class DownloadData:
    """Bulk download data result.

    Deprecated: see :class:`DownloadDataRequest`. The ``{data, totalCount}`` shape does not
    match what the server is planned to return.
    """

    data: list[dict[str, Any]] = field(default_factory=list)
    total_count: int = 0

    @classmethod
    def from_dict(cls, data: dict) -> DownloadData:
        """Build a DownloadData instance from an API response dictionary.

        Args:
            data: API response dict with a ``data`` list and optional ``totalCount``.
        Returns:
            A DownloadData populated with the items and their total count.
        """
        items = data.get("data", [])
        return cls(
            data=items,
            total_count=data.get("totalCount", len(items)),
        )


@dataclass
class OHLCRequest:
    """OHLC data request.

    Attributes:
        symbol: Ticker symbol.
        from_date: Start of the range/window.
        to_date: End of the range/window.
    """

    symbol: str
    from_date: str
    to_date: str
    timeframe: Timeframe
    page: int = DEFAULT_PAGE
    size: int = DEFAULT_SIZE

    def to_dict(self) -> dict:
        """Convert the request to an API payload with camelCase keys.

        Returns:
            Dictionary with symbol, date range, timeframe, and pagination keys.
        """
        return {
            "symbol": self.symbol,
            "from": self.from_date,
            "to": self.to_date,
            "timeFrame": self.timeframe.value,
            "pageIndex": self.page,
            "pageSize": self.size,
        }


@dataclass
class OHLCFile:
    """One OHLC Parquet file the SDK downloaded (or found already on disk).

    It holds no download link and no token. The file is the server's file as is: a 1m file
    covers a whole week and a 15m file a whole month, so it can hold days outside the range
    you asked for (filter by the time column yourself; the SDK does not read Parquet).

    Attributes:
        path: Absolute path of the file, inside the ``dest_dir`` you gave.
        symbol: Upper-case ticker symbol.
        timeframe: ``Timeframe.MINUTE_1``, ``MINUTE_15`` or ``DAY_1`` (daily history).
        period_start: First day the file covers (1m: Monday of its week; 15m: first of its
            month); None for daily history, which has no period.
        period_end: Last day the file covers (1m: Sunday; 15m: last of the month); None for
            daily history.
        size_bytes: Bytes written, or the size of the existing file when ``already_existed``.
        already_existed: True when the file was already there and ``overwrite`` was False, so
            nothing was downloaded; False when it was downloaded now (also when it replaced an
            older file with ``overwrite=True``).
    """

    path: str
    symbol: str
    timeframe: Timeframe
    period_start: date | None
    period_end: date | None
    size_bytes: int
    already_existed: bool


@dataclass
class OHLCData:
    """OHLC data result.

    Attributes:
        symbol: Ticker symbol.
        trading_date: Trading date as the server formats it (varies by endpoint; see
            ``parse_date``).
        open_price: Opening price.
        high_price: Highest price.
        low_price: Lowest price.
        close_price: Closing/last price.
        volume: Traded volume.
        value: Traded value.
        open_price_raw, high_price_raw, low_price_raw, close_price_raw, volume_raw, value_raw:
            The server's exact text for the matching number (``""`` when absent). ``volume`` is
            an ``int`` (truncated), so use ``volume_raw`` if the server sends a fractional volume.

    The numeric fields above are floats/ints and therefore approximate; each ``*_raw`` field
    holds the server's exact decimal text for the same value (``""`` when the server sent
    nothing for it). Use ``*_raw`` when exactness matters (for example ``Decimal(x_raw)``).
    """

    symbol: str
    trading_date: str
    open_price: float | int
    high_price: float | int
    low_price: float | int
    close_price: float | int
    volume: int
    value: float | int
    open_price_raw: str = ""
    high_price_raw: str = ""
    low_price_raw: str = ""
    close_price_raw: str = ""
    volume_raw: str = ""
    value_raw: str = ""

    @classmethod
    def from_list(cls, data: list[dict]) -> list[OHLCData]:
        """Build a list of OHLCData candles from a list of API dictionaries.

        Args:
            data: List of dicts with camelCase OHLC fields (open, high, low, close, volume).
        Returns:
            List of OHLCData instances, one per input candle.
        """
        return [
            cls(
                symbol=item.get("symbol", ""),
                trading_date=item.get("tradingDate", ""),
                open_price=to_number(item.get("open", 0.0)),
                high_price=to_number(item.get("high", 0.0)),
                low_price=to_number(item.get("low", 0.0)),
                close_price=to_number(item.get("close", 0.0)),
                volume=to_int(item.get("volume", 0)),
                value=to_number(item.get("value", 0.0)),
                open_price_raw=_raw_text(item.get("open")),
                high_price_raw=_raw_text(item.get("high")),
                low_price_raw=_raw_text(item.get("low")),
                close_price_raw=_raw_text(item.get("close")),
                volume_raw=_raw_text(item.get("volume")),
                value_raw=_raw_text(item.get("value")),
            )
            for item in data
        ]


@dataclass
class MarketIndexesRequest:
    """Market index information request."""

    board: Board | None = None

    def to_dict(self) -> dict:
        """Convert the request to an API payload with camelCase keys.

        Returns:
            Dictionary with a ``board`` key, or an empty dict when no board is set.
        """
        if self.board is None:
            return {}
        return {
            "board": self.board.value,
        }


@dataclass
class MarketIndexes:
    """Market indices information.

    Attributes:
        index: Index code, e.g. ``"VN30"``.
        index_name: Index name (the server repeats the code).
        board: Exchange board: a ``Board``, or the raw string for an unknown board.
        board_raw: The board exactly as the server sent it.
    """

    index: str
    index_name: str
    board: Board | str | None = None
    board_raw: str | None = None

    @classmethod
    def from_list(cls, data: list[dict]) -> list[MarketIndexes]:
        """Build a list of MarketIndexes from a list of API dictionaries.

        Args:
            data: List of dicts with ``index``, ``indexName``, and optional ``board`` keys.
        Returns:
            List of MarketIndexes instances, one per input dictionary. ``board`` is the
            matching ``Board``, or the raw string for a board this SDK does not know.
        """
        return [
            cls(
                index=item.get("index", ""),
                index_name=item.get("indexName", ""),
                board=_to_board(item.get("board")),
                board_raw=_blank_to_none(item.get("board")),
            )
            for item in data
        ]


@dataclass
class MarketIndexSummaryRequest:
    """Market index summary request.

    Attributes:
        index: Index code, e.g. ``"VN30"``.
        board: Exchange board: a ``Board``, or the raw string for an unknown board.
        trading_date: Trading date as the server formats it (varies by endpoint; see
            ``parse_date``).
    """

    index: str | None = None
    board: Board | None = None
    trading_date: str | None = None

    def to_dict(self) -> dict:
        """Convert the request to an API payload with camelCase keys.

        Returns:
            Dictionary containing only the set fields (index, board, tradingDate).
        """
        data = {}
        if self.index is not None:
            data["index"] = self.index
        if self.board is not None:
            data["board"] = self.board.value
        if self.trading_date is not None:
            data["tradingDate"] = self.trading_date
        return data


@dataclass
class MarketIndexSummary:
    """Market index summary information.

    Attributes:
        trading_date: Trading date as the server formats it (varies by endpoint; see
            ``parse_date``).
        total_buy_foreign: Foreign buy volume.
        total_sell_foreign: Foreign sell volume.
        <field>_raw: For each of the 14 decimal fields above (``total_trade_value``,
            ``index_change_percent``, ``total_buy_foreign`` ...), the server's exact text
            (``""`` when absent). Integer counters (``total_trade``, ``total_advance_stock`` ...)
            have no ``_raw``.

    The numeric fields above are floats/ints and therefore approximate; each ``*_raw`` field
    holds the server's exact decimal text for the same value (``""`` when the server sent
    nothing for it). Use ``*_raw`` when exactness matters (for example ``Decimal(x_raw)``).
    """

    trading_date: str
    total_trade: int
    total_trade_value: float
    total_match: int
    total_match_value: float
    total_deal: int
    total_deal_value: float
    index_change: float
    index_change_percent: float
    index_value: float
    total_advance_stock: int
    total_decline_stock: int
    total_steady_stock: int
    total_ceiling_stock: int
    total_floor_stock: int
    total_prop_buy: int
    total_prop_buy_value: float
    total_prop_sell: int
    total_prop_sell_value: float
    total_buy_foreign: float | None = None
    total_buy_foreign_value: float | None = None
    total_sell_foreign: float | None = None
    total_sell_foreign_value: float | None = None
    net_purchases_foreign_volume: float | None = None
    net_purchases_foreign_value: float | None = None
    total_trade_value_raw: str = ""
    total_match_value_raw: str = ""
    total_deal_value_raw: str = ""
    index_change_raw: str = ""
    index_change_percent_raw: str = ""
    index_value_raw: str = ""
    total_prop_buy_value_raw: str = ""
    total_prop_sell_value_raw: str = ""
    total_buy_foreign_raw: str = ""
    total_buy_foreign_value_raw: str = ""
    total_sell_foreign_raw: str = ""
    total_sell_foreign_value_raw: str = ""
    net_purchases_foreign_volume_raw: str = ""
    net_purchases_foreign_value_raw: str = ""

    @classmethod
    def from_list(cls, data: list[dict]) -> list[MarketIndexSummary]:
        """Build a list of MarketIndexSummary from a list of API dictionaries.

        Args:
            data: List of dicts with camelCase index summary fields (trades, values, counts).
        Returns:
            List of MarketIndexSummary instances, one per input dictionary.
        """
        return [
            cls(
                trading_date=item.get("tradingDate", ""),
                total_trade=to_int(item.get("totalTrade", 0)),
                total_trade_value=to_float(item.get("totalTradeValue", 0.0)),
                total_match=to_int(item.get("totalMatch", 0)),
                total_match_value=to_float(item.get("totalMatchValue", 0.0)),
                total_deal=to_int(item.get("totalDeal", 0)),
                total_deal_value=to_float(item.get("totalDealValue", 0.0)),
                index_change=to_float(item.get("indexChange", 0.0)),
                index_change_percent=to_float(item.get("indexChangePercentage", 0.0)),
                index_value=to_float(item.get("indexValue", 0.0)),
                total_advance_stock=to_int(item.get("totalAdvanceStock", 0)),
                total_decline_stock=to_int(item.get("totalDeclineStock", 0)),
                total_steady_stock=to_int(item.get("totalNoChangeStock", 0)),
                total_ceiling_stock=to_int(item.get("totalCeilingStock", 0)),
                total_floor_stock=to_int(item.get("totalFloorStock", 0)),
                total_prop_buy=to_int(item.get("totalPropBuy", 0)),
                total_prop_buy_value=to_float(item.get("totalPropBuyValue", 0.0)),
                total_prop_sell=to_int(item.get("totalPropSell", 0)),
                total_prop_sell_value=to_float(item.get("totalPropSellValue", 0.0)),
                total_buy_foreign=to_opt_float(item.get("totalBuyForeign")),
                total_buy_foreign_value=to_opt_float(item.get("totalBuyForeignValue")),
                total_sell_foreign=to_opt_float(item.get("totalSellForeign")),
                total_sell_foreign_value=to_opt_float(item.get("totalSellForeignValue")),
                net_purchases_foreign_volume=to_opt_float(
                    item.get("netPurchasesForeignVolume")
                ),
                net_purchases_foreign_value=to_opt_float(item.get("netPurchasesForeignValue")),
                total_trade_value_raw=_raw_text(item.get("totalTradeValue")),
                total_match_value_raw=_raw_text(item.get("totalMatchValue")),
                total_deal_value_raw=_raw_text(item.get("totalDealValue")),
                index_change_raw=_raw_text(item.get("indexChange")),
                index_change_percent_raw=_raw_text(item.get("indexChangePercentage")),
                index_value_raw=_raw_text(item.get("indexValue")),
                total_prop_buy_value_raw=_raw_text(item.get("totalPropBuyValue")),
                total_prop_sell_value_raw=_raw_text(item.get("totalPropSellValue")),
                total_buy_foreign_raw=_raw_text(item.get("totalBuyForeign")),
                total_buy_foreign_value_raw=_raw_text(item.get("totalBuyForeignValue")),
                total_sell_foreign_raw=_raw_text(item.get("totalSellForeign")),
                total_sell_foreign_value_raw=_raw_text(item.get("totalSellForeignValue")),
                net_purchases_foreign_volume_raw=_raw_text(item.get("netPurchasesForeignVolume")),
                net_purchases_foreign_value_raw=_raw_text(item.get("netPurchasesForeignValue")),
            )
            for item in data
        ]


@dataclass
class SecuritiesInfoRequest:
    """Securities information request.

    Attributes:
        symbol: Ticker symbol.
        board: Exchange board: a ``Board``, or the raw string for an unknown board.
        index: Index code, e.g. ``"VN30"``.
    """

    symbol: str | None = None
    board: Board | None = None
    index: str | None = None

    def to_dict(self) -> dict:
        """Convert the request to an API payload with camelCase keys.

        Returns:
            Dictionary containing only the set fields (symbol, board, index).
        """
        data = {}
        if self.symbol is not None:
            data["symbol"] = self.symbol
        if self.board is not None:
            data["board"] = self.board.value
        if self.index is not None:
            data["index"] = self.index
        return data


@dataclass
class SecuritiesInfo:
    """Securities information.

    .. deprecated:: 3.4.2
        ``index`` is deprecated: the ``securitiesInfo`` response has no index field, so the
        server never sends it and it is always ``None``. The field is kept (removing it
        would be a breaking change) and reading it raises no warning.

    Attributes:
        symbol: Ticker symbol.
        board: Exchange board: a ``Board``, or the raw string for an unknown board.
        index: Deprecated. The server does not send this field, so it is always ``None``
            (the ``index`` filter of the request is not echoed back).
        lot_size: Trading lot size.
        listed_shares: Number of listed shares.
        stock_type: Security type code.
        <field>_raw: For each of ``cw_exercise_price``, ``cw_execution_ratio``, ``i_index``,
            ``i_nav``, ``open_interest`` and ``settlement_price``, the server's exact text
            (``""`` when absent or empty). ``lot_size`` and ``listed_shares`` have no ``_raw``.

    The numeric fields above are floats/ints and therefore approximate; each ``*_raw`` field
    holds the server's exact decimal text for the same value (``""`` when the server sent
    nothing for it). Use ``*_raw`` when exactness matters (for example ``Decimal(x_raw)``).
    """

    symbol: str
    board: Board | str | None = None
    index: str | None = None
    symbol_name_vi: str | None = None
    symbol_name_en: str | None = None
    lot_size: int | None = None
    maturity_date: str | None = None
    first_trading_date: str | None = None
    last_trading_date: str | None = None
    cw_underlying_symbol: str | None = None
    cw_exercise_price: float | None = None
    cw_execution_ratio: float | None = None
    listed_shares: int | None = None
    icb_code: str | None = None
    icb_name: str | None = None
    i_index: float | None = None
    i_nav: float | None = None
    open_interest: float | None = None
    settlement_price: float | None = None
    stock_type: str | None = None
    cw_exercise_price_raw: str = ""
    cw_execution_ratio_raw: str = ""
    i_index_raw: str = ""
    i_nav_raw: str = ""
    open_interest_raw: str = ""
    settlement_price_raw: str = ""

    @classmethod
    def from_list(cls, data: list[dict]) -> list[SecuritiesInfo]:
        """Build a list of SecuritiesInfo from a list of API dictionaries.

        Args:
            data: List of dicts with camelCase securities fields (symbol, names, CW info, etc.).
        Returns:
            List of SecuritiesInfo instances, one per input dictionary. A numeric field the
            server omits or leaves empty is ``None`` (not 0), and an empty date is ``None``.
        """
        return [
            cls(
                symbol=item.get("symbol", ""),
                board=_to_board(item.get("board")),
                index=item.get("index"),
                symbol_name_vi=item.get("symbolNameVi"),
                symbol_name_en=item.get("symbolNameEn"),
                lot_size=to_opt_int(item.get("lotSize")),
                maturity_date=_blank_to_none(item.get("maturityDate")),
                first_trading_date=_blank_to_none(item.get("firstTradingDate")),
                last_trading_date=_blank_to_none(item.get("lastTradingDate")),
                cw_underlying_symbol=_blank_to_none(item.get("cwUnderlyingSymbol")),
                cw_exercise_price=to_opt_float(item.get("cwExercisePrice")),
                cw_execution_ratio=to_opt_float(item.get("cwExecutionRatio")),
                listed_shares=to_opt_int(item.get("listedShare")),
                icb_code=_blank_to_none(item.get("icbCode")),
                icb_name=_blank_to_none(item.get("icbName")),
                i_index=to_opt_float(item.get("iIndex")),
                i_nav=to_opt_float(item.get("iNav")),
                open_interest=to_opt_float(item.get("openInterest")),
                settlement_price=to_opt_float(item.get("settlementPrice")),
                stock_type=_blank_to_none(item.get("stockType")),
                cw_exercise_price_raw=_raw_text(item.get("cwExercisePrice")),
                cw_execution_ratio_raw=_raw_text(item.get("cwExecutionRatio")),
                i_index_raw=_raw_text(item.get("iIndex")),
                i_nav_raw=_raw_text(item.get("iNav")),
                open_interest_raw=_raw_text(item.get("openInterest")),
                settlement_price_raw=_raw_text(item.get("settlementPrice")),
            )
            for item in data
        ]


@dataclass
class MasterDataRequest:
    """Master data (reference price) request.

    Attributes:
        from_date: Start of the range/window.
        to_date: End of the range/window.
    """

    from_date: str | None = None
    to_date: str | None = None
    page: int = DEFAULT_PAGE
    size: int = DEFAULT_SIZE

    def to_dict(self) -> dict:
        """Convert the request to an API payload with the endpoint's query keys.

        Returns:
            Dictionary with pagination keys, plus the lower-case ``from``/``to`` date range
            only for the bounds that were set.
        """
        data: dict[str, Any] = {}
        if self.from_date is not None:
            data["from"] = self.from_date
        if self.to_date is not None:
            data["to"] = self.to_date
        data["pageIndex"] = self.page
        data["pageSize"] = self.size
        return data


@dataclass
class MasterData:
    """Reference price (ceiling/floor/reference) for a symbol on a trading date.

    Attributes:
        board: Exchange board: a ``Board``, or the raw string for an unknown board.
        symbol: Ticker symbol.
        trading_date: Trading date as the server formats it (varies by endpoint; see
            ``parse_date``).
        ceiling: Ceiling price of the day.
        floor: Floor price of the day.
        ref_price: Reference price of the day.
    """

    board: Board | str | None
    symbol: str
    trading_date: str
    ceiling: float
    floor: float
    ref_price: float

    @classmethod
    def from_list(cls, data: list[dict]) -> list[MasterData]:
        """Build a list of MasterData from a list of API dictionaries.

        Args:
            data: List of dicts with camelCase master data fields (exchange, symbol, prices).
        Returns:
            List of MasterData instances, one per input dictionary.
        """
        return [
            cls(
                board=_to_board(item.get("board")),
                symbol=item.get("symbol", ""),
                trading_date=item.get("tradingDate", ""),
                ceiling=to_number(item.get("ceiling", 0.0)),
                floor=to_number(item.get("floor", 0.0)),
                ref_price=to_number(item.get("refPrice", 0.0)),
            )
            for item in data
        ]


@dataclass
class CorporateActionsRequest:
    """Corporate actions request.

    Attributes:
        from_date: Start date ``YYYY/MM/DD``.
        to_date: End date ``YYYY/MM/DD`` (at most 5 days after ``from_date``).
        symbol: Ticker symbol; ``None`` asks for every security.
        language: ``"vn"`` or ``"en"``.
        page: 1-based page number.
        size: Page size; the server accepts 10, 20, 50 or 100.
    """

    from_date: str
    to_date: str
    symbol: str | None = None
    language: str = "vn"
    page: int = DEFAULT_PAGE
    size: int = 100

    def to_dict(self) -> dict:
        """Convert the request to the endpoint's query keys (``symbol`` only when set)."""
        data: dict[str, Any] = {
            "from": self.from_date,
            "to": self.to_date,
            "language": self.language,
            "pageIndex": self.page,
            "pageSize": self.size,
        }
        if self.symbol is not None:
            data["symbol"] = self.symbol
        return data


@dataclass
class CorporateAction:
    """One corporate action (dividend, bonus shares, rights issue, ...) of a security.

    Every field is the string the server sends: dates stay ``YYYY/MM/DD`` text and ``ratio``
    is not parsed, because its meaning depends on the event type. A field the server leaves
    blank (a newly announced event has no ex-right date or ratio yet) is ``""``.

    Attributes:
        symbol: Ticker symbol.
        event_title: Event name.
        exright_date: Ex-right date.
        record_date: Record date.
        issue_date: Issue date.
        exchange: Exchange code, e.g. ``"HOSE"``.
        ratio: Event ratio as text, e.g. ``"0.9388"``.
    """

    symbol: str
    event_title: str
    exright_date: str
    record_date: str
    issue_date: str
    exchange: str
    ratio: str

    @classmethod
    def from_list(cls, data: list[dict]) -> list[CorporateAction]:
        """Build a list of CorporateAction from the ``data`` rows of the API response."""
        return [
            cls(
                symbol=_text(item.get("symbol")),
                event_title=_text(item.get("eventTitle")),
                exright_date=_text(item.get("exrightDate")),
                record_date=_text(item.get("recordDate")),
                issue_date=_text(item.get("issueDate")),
                exchange=_text(item.get("exchange")),
                ratio=_text(item.get("ratio")),
            )
            for item in data
        ]


@dataclass
class SecuritiesSummaryRequest:
    """Securities summary request.

    Attributes:
        from_date: Start of the range/window.
        to_date: End of the range/window.
        symbol: Ticker symbol.
        index: Index code, e.g. ``"VN30"``.
    """

    from_date: str
    to_date: str
    symbol: str | None = None
    index: str | None = None
    page: int = DEFAULT_PAGE
    size: int = DEFAULT_SIZE

    def to_dict(self) -> dict:
        """Convert the request to an API payload with camelCase keys.

        Returns:
            Dictionary with date range and pagination keys, plus symbol/index when set.
        """
        data = {
            "from": self.from_date,
            "to": self.to_date,
            "pageIndex": self.page,
            "pageSize": self.size,
        }
        if self.symbol is not None:
            data["symbol"] = self.symbol
        if self.index is not None:
            data["index"] = self.index
        return data


@dataclass
class SecuritiesSummary:
    """Securities summary information.

    .. deprecated:: 3.4.2
        ``ceiling``, ``floor`` and ``ref_price`` are deprecated: the ``securitiesSummary``
        response has no such fields, so the server never sends them and they are always
        ``None``. Use ``get_master_data()`` for the ceiling, floor and reference price. The
        fields are kept (removing them would be a breaking change) and reading them raises
        no warning.

    Attributes:
        symbol: Ticker symbol.
        trading_date: Trading date as the server formats it (varies by endpoint; see
            ``parse_date``).
        open_price: Opening price.
        high_price: Highest price.
        low_price: Lowest price.
        close_price: Closing/last price.
        ceiling: Deprecated. The server does not send it, so it is always ``None``; use
            ``get_master_data()``.
        floor: Deprecated. The server does not send it, so it is always ``None``; use
            ``get_master_data()``.
        ref_price: Deprecated. The server does not send it, so it is always ``None``; use
            ``get_master_data()``.
        <field>_raw: For each of the 15 decimal fields (``price_change``, ``open_price``,
            ``average_price``, ``total_match_value``, ``open_interest`` ...), the server's exact
            text (``""`` when absent). Integer counters (``total_match``, ``total_buy`` ...)
            have no ``_raw``; ``ceiling``, ``floor`` and ``ref_price`` have none either.

    The numeric fields above are floats/ints and therefore approximate; each ``*_raw`` field
    holds the server's exact decimal text for the same value (``""`` when the server sent
    nothing for it). Use ``*_raw`` when exactness matters (for example ``Decimal(x_raw)``).
    """

    symbol: str
    trading_date: str
    price_change: float
    price_change_percent: float
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    average_price: float
    total_match: int
    total_match_value: float
    total_buy: int
    total_trade_buy: float
    total_sell: int
    total_trade_sell: float
    total_foreign_buy: int = 0
    total_foreign_buy_value: float = 0.0
    total_foreign_sell: int = 0
    total_foreign_sell_value: float = 0.0
    remain_foreign_room: int = 0
    total_foreign_room: int = 0
    total_deal: int = 0
    total_deal_value: float = 0.0
    open_interest: float = 0.0
    settlement_price: float = 0.0
    ceiling: float | None = None
    floor: float | None = None
    ref_price: float | None = None
    price_change_raw: str = ""
    price_change_percent_raw: str = ""
    open_price_raw: str = ""
    high_price_raw: str = ""
    low_price_raw: str = ""
    close_price_raw: str = ""
    average_price_raw: str = ""
    total_match_value_raw: str = ""
    total_trade_buy_raw: str = ""
    total_trade_sell_raw: str = ""
    total_foreign_buy_value_raw: str = ""
    total_foreign_sell_value_raw: str = ""
    total_deal_value_raw: str = ""
    open_interest_raw: str = ""
    settlement_price_raw: str = ""

    @classmethod
    def from_list(cls, data: list[dict]) -> list[SecuritiesSummary]:
        """Build a list of SecuritiesSummary from a list of API dictionaries.

        Args:
            data: List of dicts with camelCase summary fields (prices, changes, match totals).
        Returns:
            List of SecuritiesSummary instances, one per input dictionary.
        """
        return [
            cls(
                symbol=item.get("symbol", ""),
                trading_date=item.get("tradingDate", ""),
                price_change=to_number(item.get("priceChange", 0.0)),
                price_change_percent=to_number(item.get("priceChangePercentage", 0.0)),
                open_price=to_number(item.get("open", 0.0)),
                high_price=to_number(item.get("high", 0.0)),
                low_price=to_number(item.get("low", 0.0)),
                close_price=to_number(item.get("close", 0.0)),
                average_price=to_number(item.get("average", 0.0)),
                total_match=to_int(item.get("totalMatch", 0)),
                total_match_value=to_number(item.get("totalMatchValue", 0.0)),
                total_buy=to_int(item.get("totalBuy", 0)),
                total_trade_buy=to_number(item.get("totalTradeBuy", 0.0)),
                total_sell=to_int(item.get("totalSell", 0)),
                total_trade_sell=to_number(item.get("totalTradeSell", 0.0)),
                total_foreign_buy=to_int(item.get("totalForeignBuy", 0)),
                total_foreign_buy_value=to_number(item.get("totalForeignBuyValue", 0.0)),
                total_foreign_sell=to_int(item.get("totalForeignSell", 0)),
                total_foreign_sell_value=to_number(item.get("totalForeignSellValue", 0.0)),
                remain_foreign_room=to_int(item.get("remainForeignRoom", 0)),
                total_foreign_room=to_int(item.get("totalForeignRoom", 0)),
                total_deal=to_int(item.get("totalDeal", 0)),
                total_deal_value=to_number(item.get("totalDealValue", 0.0)),
                open_interest=to_number(item.get("openInterest", 0.0)),
                settlement_price=to_number(item.get("settlementPrice", 0.0)),
                ceiling=to_opt_float(item.get("ceiling")),
                floor=to_opt_float(item.get("floor")),
                ref_price=to_opt_float(item.get("refPrice")),
                price_change_raw=_raw_text(item.get("priceChange")),
                price_change_percent_raw=_raw_text(item.get("priceChangePercentage")),
                open_price_raw=_raw_text(item.get("open")),
                high_price_raw=_raw_text(item.get("high")),
                low_price_raw=_raw_text(item.get("low")),
                close_price_raw=_raw_text(item.get("close")),
                average_price_raw=_raw_text(item.get("average")),
                total_match_value_raw=_raw_text(item.get("totalMatchValue")),
                total_trade_buy_raw=_raw_text(item.get("totalTradeBuy")),
                total_trade_sell_raw=_raw_text(item.get("totalTradeSell")),
                total_foreign_buy_value_raw=_raw_text(item.get("totalForeignBuyValue")),
                total_foreign_sell_value_raw=_raw_text(item.get("totalForeignSellValue")),
                total_deal_value_raw=_raw_text(item.get("totalDealValue")),
                open_interest_raw=_raw_text(item.get("openInterest")),
                settlement_price_raw=_raw_text(item.get("settlementPrice")),
            )
            for item in data
        ]


@dataclass
class DownloadLimits:
    """Limits of one OHLC file download call (pass as ``limits=`` or set ``download_limits``).

    The defaults are the SDK's own proposals. Public options are ``max_file_bytes``,
    ``max_requests`` and ``file_deadline_s``; each can differ per call (the ``limits`` argument
    of the ``download_ohlc_*`` methods) and the service's ``download_limits`` is the default.

    Attributes:
        max_file_bytes: A file larger than this is cancelled (default 2 GiB).
        max_requests: A 1m range needing more ``GET data/file`` requests than this is refused
            before any request is sent (default 60, about ten years).
        file_deadline_s: Total time allowed for one file, in seconds, all tries together
            (default 30 minutes). When it runs out the call fails; it is not retried and no new
            link is asked for.
        max_attempts: INTERNAL, not part of the public API (may change or go away): tries per
            file over every retryable failure (default 3).
        chunk_size: INTERNAL, not part of the public API (may change or go away): bytes read
            from the body at a time (default 1 MiB).
    """

    max_file_bytes: int = 2 * 1024**3
    max_requests: int = 60
    file_deadline_s: float = 30 * 60
    max_attempts: int = 3
    chunk_size: int = 1024 * 1024

    def validate(self) -> None:
        """Refuse a non-positive or non-numeric limit."""
        for name in ("max_file_bytes", "max_requests", "max_attempts", "chunk_size"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValidationError(f"{name} must be a positive integer")
        value = self.file_deadline_s
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
            raise ValidationError("file_deadline_s must be a positive number")
