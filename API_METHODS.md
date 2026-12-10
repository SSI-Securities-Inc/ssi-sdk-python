# API_METHODS.md — every public method

> Maintained by hand in 3.4.2 (signatures and the first line of each docstring, checked against the code). The generator `tools/gen_api_methods.py` that older versions of this file mention is not in this repository, and there is no test that fails when this file is out of date: when you change a signature, update this file yourself.
> Narrative guides: `README.md` (usage), `AGENT.md` (cheat sheet), `CHANGELOG.md`.

Clients: `Auth`/`AsyncAuth`, `Data`/`AsyncData`, `Trading`/`AsyncTrading`, `Stream`/`AsyncStream` (see `ssi_sdk/client.py`).

## DEBUG log of REST calls

This is a setting, not a method. With `Config(log_level="DEBUG")` every REST call of the clients below writes one request line and one response line to the `ssi_sdk` logger, with secrets masked. A line shows the method, the path, the masked query, the headers, the masked body, the status, the time in ms, and the size in bytes (a request or trace id shows only inside the headers, when the server sends one). `Authorization` shows `Bearer [redacted]`; passwords, API keys and secrets, tokens, OTP / PIN, signatures, cookies, `clientId`, `deviceId`, `username`, `dataLink`, `transactionId` and `accountName` are hidden; account numbers keep their last 3 characters (`***789`); business data (prices, volumes, symbols, balances, order ids) is not masked. The `download_ohlc_*` methods print every request they make, tagged `[seg i/N]` (listing request), `[file k/M]` (file of that listing request that the SDK handles) and `try=k` (try number, shown from 2); the file download step prints metadata only. At any other level (the default is `"INFO"`) nothing extra is printed and no masking work is done.

**Warning:** DEBUG logs contain business data such as order contents and balances even though secrets are masked; do not enable DEBUG in production, and treat DEBUG logs as sensitive.

Line format, masking rules and known limits of the masking: `AGENT.md` section 2.4 and `README.md` section 8.

## Authentication

Reach it through `auth.token_manager` (also delegated onto `auth`). Every method below exists in a sync class (`TokenManager`) and an async class (`AsyncTokenManager`) with the same name and arguments; in the async class call it with `await`.

| Method | Arguments | What it does |
|---|---|---|
| `authenticate` | `(otp: str \| None = None, transaction_id: str \| None = None) -> Token` | Authenticate using consumer credentials and OTP to obtain an access token. |
| `ensure_authenticated` | `(otp: str \| None = None, transaction_id: str \| None = None, poll_interval_ms: float \| None = None, poll_max_retries: int \| None = None) -> str` | Ensure a valid token is available, refreshing or authenticating as needed. |
| `refresh` | `() -> Token` | Obtain a new access token using the current refresh token. |
| `request_otp` | `() -> dict` | Request an OTP to be sent (normal OTP) or pushed for approval (Smart OTP). |
| `request_otp_typed` | `() -> OTPResponse` | Request an OTP and return it as an :class:`OTPResponse`. |
| `set_token` | `(token: Token) -> None` | Manually set the access token (for advanced use cases). |

Properties and callbacks (assign a function to `on_*`):

| Name | What it is |
|---|---|
| `access_token` | The current access token string. |
| `can_refresh` | Whether the current token can still be refreshed (refresh token not expired). |
| `has_refresh_token` | Whether a refresh token is available. |
| `is_token_expired` | Whether the current access token is missing or (nearly) expired. |
| `token` | The current token. |

## Market data

Reach it through `data.market_data`. Every method below exists in a sync class (`MarketDataService`) and an async class (`AsyncMarketDataService`) with the same name and arguments; in the async class call it with `await`.

| Method | Arguments | What it does |
|---|---|---|
| `download_ohlc_by_date` | `(symbol: str, timeframe: Timeframe, date: str, dest_dir: str \| os.PathLike[str], *, overwrite: bool = False, limits: DownloadLimits \| None = None) -> list[OHLCFile]` | Download the OHLC Parquet file(s) that cover one day (`YYYY/MM/DD`, not after today in UTC+7). `timeframe` is `MINUTE_1` or `MINUTE_15` (`1d` is refused). Same as `download_ohlc_by_range(symbol, timeframe, date, date, dest_dir)`. Returns whole files (1m weekly, 15m monthly), which may hold days outside the request; the SDK does not read Parquet. Empty list when the server has no data. `overwrite` and `limits` are keyword-only. `overwrite=False` (default) keeps a file already on disk (the current week/month file may then lack the newest data; pass `True` to refresh). `limits` is a `DownloadLimits` for this call (default `None` = `download_limits` of the service). |
| `download_ohlc_by_range` | `(symbol: str, timeframe: Timeframe, from_date: str, to_date: str, dest_dir: str \| os.PathLike[str], *, overwrite: bool = False, limits: DownloadLimits \| None = None) -> list[OHLCFile]` | Download the OHLC Parquet files that cover a date range, one after another, oldest period first. `to_date` is not after today (UTC+7) and not before `from_date`; a 1m range needing more than `max_requests` listing requests is refused. A failure stops the call and returns nothing; finished files stay on disk. `overwrite` and `limits` are keyword-only. `overwrite=False` (default) keeps a file already on disk (the current week/month file may then lack the newest data; pass `True` to refresh). `limits` is a `DownloadLimits` for this call (default `None` = `download_limits` of the service). |
| `download_ohlc_by_year` | `(symbol: str, timeframe: Timeframe, year: int, dest_dir: str \| os.PathLike[str], *, overwrite: bool = False, limits: DownloadLimits \| None = None) -> list[OHLCFile]` | Download the OHLC Parquet files that cover one calendar year (1-9999, not after the current year in UTC+7). The current year ends today. `overwrite` and `limits` are keyword-only. `overwrite=False` (default) keeps a file already on disk (the current week/month file may then lack the newest data; pass `True` to refresh). `limits` is a `DownloadLimits` for this call (default `None` = `download_limits` of the service). |
| `download_ohlc_daily_history` | `(symbol: str, dest_dir: str \| os.PathLike[str], *, overwrite: bool = False, limits: DownloadLimits \| None = None) -> list[OHLCFile]` | Download the whole 1d OHLC history of a symbol as one file `<SYMBOL>.parquet` (`period_start` and `period_end` are `None`). No `timeframe` argument. `overwrite` and `limits` are keyword-only. `overwrite=False` (default) keeps a file already on disk (the file may then lack the newest data; pass `True` to refresh). `limits` is a `DownloadLimits` for this call (default `None` = `download_limits` of the service). |
| `get_board_summary` | `(board: Board) -> MarketIndexSummary \| None` | Get the latest summary for an exchange board. |
| `get_board_summary_historical` | `(board: Board, trading_date: str) -> MarketIndexSummary \| None` | Get the summary for an exchange board on a specific trading date. ``trading_date`` must be a real ``YYYY/MM/DD`` date (else ``ValidationError`` before sending). |
| `get_index_summary` | `(index: str) -> MarketIndexSummary \| None` | Get the latest summary for an index. |
| `get_index_summary_historical` | `(index: str, trading_date: str) -> MarketIndexSummary \| None` | Get the summary for an index on a specific trading date. ``trading_date`` must be a real ``YYYY/MM/DD`` date (else ``ValidationError`` before sending). |
| `get_corporate_actions` | `(symbol: str \| None = None, language: str = "vn") -> list[CorporateAction]` | Get today's corporate actions (dividends, bonus shares, rights issues, ...). |
| `get_corporate_actions_historical` | `(from_date: str, to_date: str, symbol: str \| None = None, language: str = "vn") -> list[CorporateAction]` | Get corporate actions in a past date range (at most 5 days). |
| `get_indexes` | `() -> list[MarketIndexes]` | Get all market indexes. |
| `get_indexes_by_board` | `(board: Board) -> list[MarketIndexes]` | Get market indexes for a specific exchange board. |
| `get_master_data` | `() -> list[MasterData]` | Get today's reference price data (ceiling/floor/reference) for all symbols. |
| `get_master_data_historical` | `(from_date: str, to_date: str) -> list[MasterData]` | Get reference price data (ceiling/floor/reference) for all symbols. |
| `get_ohlc_15minute` | `(symbol: str) -> list[OHLCData]` | Get 15-minute OHLC bars for the latest trading day. |
| `get_ohlc_15minute_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Get 15-minute OHLC bars between two dates. |
| `get_ohlc_1day_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Get 1-day OHLC bars between two dates. |
| `get_ohlc_1hour` | `(symbol: str) -> list[OHLCData]` | Get 1-hour OHLC bars for the latest trading day. |
| `get_ohlc_1hour_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Get 1-hour OHLC bars between two dates. |
| `get_ohlc_1minute` | `(symbol: str) -> list[OHLCData]` | Get 1-minute OHLC bars for the latest trading day. |
| `get_ohlc_1minute_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Get 1-minute OHLC bars between two dates. |
| `get_ohlc_1month_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Deprecated: the server does not serve 1-month OHLC bars. |
| `get_ohlc_1week_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Deprecated: the server does not serve 1-week OHLC bars. |
| `get_ohlc_3minute` | `(symbol: str) -> list[OHLCData]` | Get 3-minute OHLC bars for the latest trading day. |
| `get_ohlc_3minute_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Get 3-minute OHLC bars between two dates. |
| `get_ohlc_5minute` | `(symbol: str) -> list[OHLCData]` | Get 5-minute OHLC bars for the latest trading day. |
| `get_ohlc_5minute_historical` | `(symbol: str, from_date: str, to_date: str, page: int = 1, size: int = 1000) -> list[OHLCData]` | Get 5-minute OHLC bars between two dates. |
| `get_ohlc_all` | `(symbol: str, timeframe: Timeframe, from_date: str \| None = None, to_date: str \| None = None, size: int = 1000, ascending: bool = False) -> list[OHLCData]` | Fetch every OHLC bar in a range across all pages. |
| `get_securities_info` | `(symbol: str) -> SecuritiesInfo \| None` | Get the info record for a single security. |
| `get_securities_info_by_board` | `(board: Board) -> list[SecuritiesInfo]` | Get info records for all securities on an exchange board. |
| `get_securities_info_by_index` | `(index: str) -> list[SecuritiesInfo]` | Get info records for all securities in an index. |
| `get_securities_summary` | `(symbol: str) -> list[SecuritiesSummary]` | Get today's securities summary for a symbol. |
| `get_securities_summary_by_index` | `(index: str) -> list[SecuritiesSummary]` | Get today's securities summary for all members of an index. |
| `get_securities_summary_by_index_historical` | `(index: str, from_date: str, to_date: str) -> list[SecuritiesSummary]` | Get the securities summary for index members between two dates. |
| `get_securities_summary_historical` | `(symbol: str, from_date: str, to_date: str) -> list[SecuritiesSummary]` | Get the securities summary for a symbol between two dates. |
| `iter_ohlc` | `(symbol: str, timeframe: Timeframe, from_date: str \| None = None, to_date: str \| None = None, size: int = 1000) -> Iterator[OHLCData]` | Iterate over every OHLC bar in a range, fetching page after page. |

The four `download_ohlc_*` methods return `list[OHLCFile]` (`path`, `symbol`, `timeframe`, `period_start`, `period_end`, `size_bytes`, `already_existed`; no download link or token). `DownloadLimits` (`from ssi_sdk.models import DownloadLimits`) has `max_file_bytes` (default 2 GiB), `max_requests` (60) and `file_deadline_s` (1800 s, for the whole file); `max_attempts` and `chunk_size` are internal. The service attribute `download_limits` holds the default. `Config.download_hosts` (default empty) lists hosts besides the `api_url` host that a download link may use; the access token is sent to them. Errors: `ValidationError` for bad input (nothing is sent) or a local destination problem (`dest_dir` is a file or cannot be created or written; the target path is a directory or another non-regular file; the temporary file cannot be created; the last two are found after the listing request); `APIError` for network, server, an unexpected listing answer (for example `files` null), a link that is not allowed, an empty or oversize file, a failed write or rename of the file (for example a full disk) or an expired deadline; `AuthenticationError` / `ForbiddenError` / `RateLimitError` as the server answers. Not yet checked against the live server. Guide: `README.md` section 3.1b.

## Account

Reach it through `trading.account`. Every method below exists in a sync class (`AccountService`) and an async class (`AsyncAccountService`) with the same name and arguments; in the async class call it with `await`.

| Method | Arguments | What it does |
|---|---|---|
| `get_account_info` | `() -> list[Account]` | Get the list of accessible trading accounts. |

## Portfolio

Reach it through `trading.portfolio`. Every method below exists in a sync class (`PortfolioService`) and an async class (`AsyncPortfolioService`) with the same name and arguments; in the async class call it with `await`.

| Method | Arguments | What it does |
|---|---|---|
| `get_closed_derivative_positions` | `(account_no: str, query_summary: bool = True) -> list[DerivativePosition]` | Get closed derivative positions for a trading account. Returns ``[]`` (not an error) when the account has none. |
| `get_derivative_balance` | `(account_no: str) -> DerivativeAccountBalance` | Get the derivative account balance for a trading account. |
| `get_derivative_positions` | `(account_no: str, query_summary: bool = True) -> list[AllDerivativePosition]` | Get all derivative positions for a trading account. |
| `get_derivative_ppmmr` | `(account_no: str) -> DerivativePPMMR` | Get derivative purchasing power and maintenance margin ratio for a trading account. |
| `get_equity_balance` | `(account_no: str) -> EquityAccountBalance` | Get the equity account balance for a trading account. |
| `get_equity_positions` | `(account_no: str, query_summary: bool = True) -> list[EquityPosition]` | Get equity positions for a trading account. |
| `get_equity_ppmmr` | `(account_no: str) -> EquityPPMMR` | Get equity purchasing power and maintenance margin ratio for a trading account. |
| `get_historical_orders` | `(account_no: str, from_date: str, to_date: str, symbol: str \| None = None, order_status: OrderStatus \| str \| None = None) -> list[Order]` | Get historical orders for a trading account within a date range. |
| `get_open_derivative_positions` | `(account_no: str, query_summary: bool = True) -> list[DerivativePosition]` | Get open derivative positions for a trading account. Returns ``[]`` (not an error) when the account has none. |
| `get_today_orders` | `(account_no: str, symbol: str \| None = None, order_status: OrderStatus \| str \| None = None) -> list[Order]` | Get today's orders for a trading account. |

## Trading (orders, FCO, batch)

Reach it through `trading.trading`. Every method below exists in a sync class (`TradingService`) and an async class (`AsyncTradingService`) with the same name and arguments; in the async class call it with `await`.

| Method | Arguments | What it does |
|---|---|---|
| `cancel_batch_orders` | `(orders: list[BatchCancelOrderItem]) -> BatchOrderResponse` | Cancel a batch of orders in one signed request (``DELETE /order/batch``). At most ``Config.max_batch_orders`` (SDK default 20; the server's code default is 50, production value not confirmed). |
| `cancel_fco` | `(fco_id: str, code: str \| None = None) -> FCOCancelResponse` | Cancel a FCO. |
| `cancel_order` | `(account_no: str, client_request_id: str) -> CancelOrderResponse` | Cancel an existing order identified by client request ID. |
| `cancel_order_by_order_id` | `(account_no: str, order_id: str) -> CancelOrderResponse` | Cancel an existing order identified by server order ID. |
| `get_fco_by_account_no` | `(account_no: str, page_index: int \| None = None, page_size: int \| None = None) -> FCOListResponse` | Get all FCO orders for a trading account. |
| `get_fco_by_date` | `(account_no: str, from_date: str, to_date: str, page_index: int \| None = None, page_size: int \| None = None) -> FCOListResponse` | Get FCO orders filtered by date range. Dates only, ``YYYY/MM/DD``: a value with a time raises ``ValidationError`` before sending. |
| `get_fco_by_id` | `(account_no: str, fco_id: str) -> FCOInfo \| None` | Get a single FCO order by FCO ID. |
| `get_fco_by_status` | `(account_no: str, process_status: FCOStatusLike \| list[FCOStatusLike], page_index: int \| None = None, page_size: int \| None = None) -> FCOListResponse` | Get FCO orders filtered by processing status. |
| `get_fco_by_symbol` | `(account_no: str, symbol: str, page_index: int \| None = None, page_size: int \| None = None) -> FCOListResponse` | Get FCO orders filtered by stock or derivative symbol. |
| `get_fco_order_book` | `(fco_id: str, page_index: int \| None = None, page_size: int \| None = None) -> FCOOrderBookResponse` | Get the order book/history of a conditional FCO order. |
| `get_fco_status_history` | `(fco_id: str) -> list[FCOStatusHistoryItem]` | Get the status transitions of a conditional (FCO) order. |
| `get_max_buy_sell` | `(account_no: str, symbol: str, price: PriceLike) -> MaxBuySellResponse` | Get the maximum buy/sell quantities for a symbol at a given price. |
| `get_max_buy_sell_at_market_price` | `(account_no: str, symbol: str) -> MaxBuySellResponse` | Get the maximum buy/sell quantities for a symbol at the current market price. |
| `modify_order_price` | `(account_no: str, client_request_id: str, price: PriceLike) -> ModifyOrderResponse` | Modify the price of an existing order identified by client request ID. |
| `modify_order_price_by_order_id` | `(account_no: str, order_id: str, price: PriceLike) -> ModifyOrderResponse` | Modify the price of an existing order identified by server order ID. |
| `modify_order_quantity` | `(account_no: str, client_request_id: str, quantity: int) -> ModifyOrderResponse` | Modify the quantity of an existing order identified by client request ID. |
| `modify_order_quantity_by_order_id` | `(account_no: str, order_id: str, quantity: int) -> ModifyOrderResponse` | Modify the quantity of an existing order identified by server order ID. |
| `place_atc_order` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, client_request_id: str \| None = None) -> PlaceOrderResponse` | Place an at-the-close (ATC) order matched at the closing auction price. |
| `place_ato_order` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, client_request_id: str \| None = None) -> PlaceOrderResponse` | Place an at-the-open (ATO) order matched at the opening auction price. |
| `place_batch_orders` | `(orders: list[BatchPlaceOrderItem]) -> BatchOrderResponse` | Place a batch of orders in one signed request (``POST /order/batch``). At most ``Config.max_batch_orders`` (SDK default 20; the server's code default is 50, production value not confirmed). |
| `place_fco_bull_bear` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, price: PriceLike, price_slip: NumberLike, tp_active_price: NumberLike, sl_active_price: NumberLike, tp_price: PriceLike \| OrderType, sl_price: PriceLike \| OrderType, tp_slip: NumberLike, sl_slip: NumberLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place fco bull bear. |
| `place_fco_gtd` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, price: PriceLike \| OrderType, price_slip: NumberLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place a GTD order. |
| `place_fco_oco` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, tp_active_price: NumberLike, sl_active_price: NumberLike, tp_price: PriceLike \| OrderType, sl_price: PriceLike \| OrderType, tp_slip: NumberLike, sl_slip: NumberLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place a OCO order. |
| `place_fco_stop` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, stop_price: NumberLike, operator: FCOOperatorLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place a stop order. |
| `place_fco_stop_limit` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, price: PriceLike, price_slip: NumberLike, stop_price: NumberLike, operator: FCOOperatorLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place a stop order. |
| `place_fco_trailing_stop` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, active_price: NumberLike, trailing_amount: NumberLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place a stop order. |
| `place_fco_trailing_stop_limit` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, active_price: NumberLike, trailing_amount: NumberLike, price_slip: NumberLike, from_date: str, to_date: str, code: str \| None = None) -> FCOPlaceResponse` | Place a stop order. |
| `place_limit_order` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, price: PriceLike, client_request_id: str \| None = None) -> PlaceOrderResponse` | Place a limit (LO) order at a specified price. |
| `place_market_order` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, client_request_id: str \| None = None) -> PlaceOrderResponse` | Place a market (MTL) order to execute at the best available price. |
| `place_order` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, price: PriceLike, order_type: OrderType, client_request_id: str \| None = None) -> PlaceOrderResponse` | Place a new order of any order type. |

## Streaming

Reach it through `stream.streaming`. Every method below exists in a sync class (`StreamingService`) and an async class (`AsyncStreamingService`) with the same name and arguments; in the async class call it with `await`.

| Method | Arguments | What it does |
|---|---|---|
| `connect` | `() -> None` | Open the WebSocket connection. |
| `disconnect` | `() -> None` | Close the WebSocket connection (and stop the ping loop, if one is running). |
| `list_subscription` | `(timeout_ms: float = 5000) -> dict[str, list[str]]` | Ask the server which topics this connection is subscribed to. |
| `ping` | `(on_response: Callable[[dict], Any] \| None = None, interval_ms: float \| None = None) -> None` | Send a ping to the WebSocket server. |
| `subscribe_board` | `(boards: list[Board], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to trade, quote, and foreign-room channels for the given boards. |
| `subscribe_candles` | `(symbols: list[str], interval: Timeframe \| StreamInterval, on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_symbol_ohlcv`. Subscribe to OHLCV channels for the given symbols. |
| `subscribe_exchange_trades` | `(boards: list[Board], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_board`. Subscribe to trade, quote, and foreign-room channels for the given boards. |
| `subscribe_foreign_room` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_symbol_room`. Subscribe to foreign room channels for the given symbols. |
| `subscribe_index` | `(indices: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to trade, quote, and foreign-room channels for the given indices. |
| `subscribe_index_constituents` | `(indices: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_index`. Subscribe to trade, quote, and foreign-room channels for the given indices. |
| `subscribe_index_summary` | `(indices: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to index summaries (``indexsummary.<code>``). |
| `subscribe_index_ticks` | `(indices: list[str], interval: Timeframe \| StreamInterval \| None = None, on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_index_trade`. Subscribe to the ticks of the index itself (``trade.index.<code>``). |
| `subscribe_index_trade` | `(indices: list[str], interval: Timeframe \| StreamInterval \| None = None, on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to the ticks of the index itself (``trade.index.<code>``). |
| `subscribe_market` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to master data (ceiling, floor, reference price) for symbols or boards. |
| `subscribe_market_flag` | `(on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to market session flags (ATO, LO, ATC, ...) for all boards. |
| `subscribe_master_data` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_market`. Subscribe to master data (ceiling, floor, reference price) for symbols or boards. |
| `subscribe_odd_lot` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_symbol_odd_lot`. Subscribe to odd-lot channels for the given symbols. |
| `subscribe_order_status` | `(account_no: str = '*', on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to order status updates. |
| `subscribe_orders` | `(account_no: str = '*', on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_order_status`. Subscribe to order status updates. |
| `subscribe_portfolio` | `(account_no: str = '*', on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to portfolio changes. |
| `subscribe_positions` | `(account_no: str = '*', on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_portfolio`. Subscribe to portfolio changes. |
| `subscribe_put_through` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_symbol_put_through`. Subscribe to put-through channels for the given symbols. |
| `subscribe_quotes` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_symbol_quote`. Subscribe to quote channels for the given symbols. |
| `subscribe_session_flag` | `(on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_market_flag`. Subscribe to market session flags (ATO, LO, ATC, ...) for all boards. |
| `subscribe_symbol` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to trade, quote, and foreign-room channels for the given symbols. |
| `subscribe_symbol_odd_lot` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to odd-lot channels for the given symbols. |
| `subscribe_symbol_ohlcv` | `(symbols: list[str], interval: Timeframe \| StreamInterval, on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to OHLCV channels for the given symbols. |
| `subscribe_symbol_put_through` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to put-through channels for the given symbols. |
| `subscribe_symbol_quote` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to quote channels for the given symbols. |
| `subscribe_symbol_room` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to foreign room channels for the given symbols. |
| `subscribe_symbol_trade` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Subscribe to trade channels for the given symbols. |
| `subscribe_trades` | `(symbols: list[str], on_response: Callable[[dict], Any] \| None = None) -> None` | Alias of `subscribe_symbol_trade`. Subscribe to trade channels for the given symbols. |
| `unsubscribe_all` | `() -> dict[str, list[str]]` | Unsubscribe from everything this connection is subscribed to. |
| `unsubscribe_board` | `(boards: list[Board]) -> None` | Unsubscribe from trade, quote, and foreign-room channels for the given boards. |
| `unsubscribe_candles` | `(symbols: list[str], interval: Timeframe \| StreamInterval) -> None` | Alias of `unsubscribe_symbol_ohlcv`. Unsubscribe from OHLCV channels for the given symbols. |
| `unsubscribe_exchange_trades` | `(boards: list[Board]) -> None` | Alias of `unsubscribe_board`. Unsubscribe from trade, quote, and foreign-room channels for the given boards. |
| `unsubscribe_foreign_room` | `(symbols: list[str]) -> None` | Alias of `unsubscribe_symbol_room`. Unsubscribe from foreign room channels for the given symbols. |
| `unsubscribe_index` | `(indices: list[str]) -> None` | Unsubscribe from trade, quote, and foreign-room channels for the given indices. |
| `unsubscribe_index_constituents` | `(indices: list[str]) -> None` | Alias of `unsubscribe_index`. Unsubscribe from trade, quote, and foreign-room channels for the given indices. |
| `unsubscribe_index_summary` | `(indices: list[str]) -> None` | Unsubscribe from index summaries for the given index codes. |
| `unsubscribe_index_ticks` | `(indices: list[str], interval: Timeframe \| StreamInterval \| None = None) -> None` | Alias of `unsubscribe_index_trade`. Unsubscribe from ``trade.index.<code>`` topics (same ``interval`` as subscribed). |
| `unsubscribe_index_trade` | `(indices: list[str], interval: Timeframe \| StreamInterval \| None = None) -> None` | Unsubscribe from ``trade.index.<code>`` topics (same ``interval`` as subscribed). |
| `unsubscribe_market` | `(symbols: list[str]) -> None` | Unsubscribe from master data for the given symbols or boards. |
| `unsubscribe_market_flag` | `() -> None` | Unsubscribe from market session flags. |
| `unsubscribe_master_data` | `(symbols: list[str]) -> None` | Alias of `unsubscribe_market`. Unsubscribe from master data for the given symbols or boards. |
| `unsubscribe_odd_lot` | `(symbols: list[str]) -> None` | Alias of `unsubscribe_symbol_odd_lot`. Unsubscribe from odd-lot channels for the given symbols. |
| `unsubscribe_order_status` | `(account_no: str = '*') -> None` | Unsubscribe from ``order.<account>`` events (use the account given to subscribe). |
| `unsubscribe_orders` | `(account_no: str = '*') -> None` | Alias of `unsubscribe_order_status`. Unsubscribe from ``order.<account>`` events (use the account given to subscribe). |
| `unsubscribe_portfolio` | `(account_no: str = '*') -> None` | Unsubscribe from ``portfolio.<account>`` events. |
| `unsubscribe_positions` | `(account_no: str = '*') -> None` | Alias of `unsubscribe_portfolio`. Unsubscribe from ``portfolio.<account>`` events. |
| `unsubscribe_put_through` | `(symbols: list[str]) -> None` | Alias of `unsubscribe_symbol_put_through`. Unsubscribe from put-through channels for the given symbols. |
| `unsubscribe_quotes` | `(symbols: list[str]) -> None` | Alias of `unsubscribe_symbol_quote`. Unsubscribe from quote channels for the given symbols. |
| `unsubscribe_session_flag` | `() -> None` | Alias of `unsubscribe_market_flag`. Unsubscribe from market session flags. |
| `unsubscribe_symbol` | `(symbols: list[str]) -> None` | Unsubscribe from trade, quote, and foreign-room channels for the given symbols. |
| `unsubscribe_symbol_odd_lot` | `(symbols: list[str]) -> None` | Unsubscribe from odd-lot channels for the given symbols. |
| `unsubscribe_symbol_ohlcv` | `(symbols: list[str], interval: Timeframe \| StreamInterval) -> None` | Unsubscribe from OHLCV channels for the given symbols. |
| `unsubscribe_symbol_put_through` | `(symbols: list[str]) -> None` | Unsubscribe from put-through channels for the given symbols. |
| `unsubscribe_symbol_quote` | `(symbols: list[str]) -> None` | Unsubscribe from quote channels for the given symbols. |
| `unsubscribe_symbol_room` | `(symbols: list[str]) -> None` | Unsubscribe from foreign room channels for the given symbols. |
| `unsubscribe_symbol_trade` | `(symbols: list[str]) -> None` | Unsubscribe from trade channels for the given symbols. |
| `unsubscribe_trades` | `(symbols: list[str]) -> None` | Alias of `unsubscribe_symbol_trade`. Unsubscribe from trade channels for the given symbols. |
| `wait` | `(timeout_ms: float \| None = None) -> None` | Await until the connection is closed or *timeout_ms* milliseconds elapse. |

Properties and callbacks (assign a function to `on_*`):

| Name | What it is |
|---|---|
| `is_connected` | Whether the socket is currently open. |
| `last_close_info` | Close code + reason (``CloseInfo``) of the last server-side close (``None`` before the first). Not set by your own ``disconnect()`` or a handshake refusal. |
| `last_error` | The error that ended the connection for good (``None`` while healthy). |
| `on_close` | Callback ``f(CloseInfo)`` called once each time the server (or the network) ends the connection (code 1006 when the socket dropped without a close frame, 1005 for a close frame without a status). Not called for your own ``disconnect()`` or when the handshake is refused. A coroutine function runs on the async client only. |
| `on_connection` | Callback ``f(ConnectionEvent)`` for connected / reconnected / disconnected / failed. |
| `on_data` | Get the current callback for market data messages. |
| `on_heartbeat` | Get the current callback for heartbeat messages. |
| `on_index_summary` | Callback for ``IndexSummaryMessage`` (full index data from ``indexsummary.<code>``). |
| `on_market_flag` | Callback for ``MarketFlagMessage`` (session flags: ATO/LO/ATC...). |
| `on_order` | Callback for ``OrderStatusMessage`` (``orderEvent``: an order changed status). |
| `on_order_match` | Callback for ``OrderMatchMessage`` (``orderMatchEvent``: a fill of your order). |
| `on_portfolio` | Callback for ``PortfolioMessage`` (derivative position updates). |
| `on_trading` | Get the current callback for trading messages. |
| `reconnect_count` | How many times the socket was re-opened after a drop. |

## Trading WebSocket

Reach it through `ssi_sdk.trading_ws(auth)` / `async_trading_ws(auth)`. Every method below exists in a sync class (`TradingWSService`) and an async class (`AsyncTradingWSService`) with the same name and arguments; in the async class call it with `await`.

Signed commands (`order.*`, `fco.place` / `fco.cancel`) are signed as hex with the default `signature_encoding="auto"` (same as `"hex"`; `"base64"` signs as base64). Every command is sent once: a refused signature (401006 / 401008 / 401013) raises `TradingWSError` with the server's code at once and the command is never re-sent, in any mode.

| Method | Arguments | What it does |
|---|---|---|
| `amend_order` | `(account_no: str, price: PriceLike \| None = None, quantity: int \| None = None, order_id: str \| None = None, client_request_id: str \| None = None) -> ModifyOrderResponse` | Change the price or the quantity (not both) of one order (``order.amend``). |
| `batch_cancel_orders` | `(orders: list[BatchCancelOrderItem]) -> TradingWSResponse` | Cancel a batch of orders atomically (``order.batchCancel``); same input as REST |
| `batch_new_orders` | `(orders: list[BatchPlaceOrderItem]) -> TradingWSResponse` | Place a batch of orders atomically (``order.batchNew``); same input as REST |
| `cancel_batch_orders` | `(orders: list[BatchCancelOrderItem]) -> BatchOrderResponse` | Typed form of ``batch_cancel_orders`` (``order.batchCancel``): same input, same frame. ``success=True`` on an item only means the server received the cancel. |
| `cancel_fco` | `(fco_id: str, code: str \| None = None) -> FCOCancelResponse` | Cancel a conditional order (``fco.cancel``, scope ``tradingws:fco:delete``). |
| `cancel_order` | `(account_no: str, order_id: str \| None = None, client_request_id: str \| None = None) -> CancelOrderResponse` | Cancel one order identified by exactly one of ``order_id`` / ``client_request_id``. |
| `close` | `() -> None` | Close the socket and wake any waiting request (call it when you are done). |
| `command` | `(method: str, params: dict[str, Any]) -> TradingWSResponse` | Send any command and return its first response frame (no retry). |
| `fco_order_book` | `(fco_id: str, page_index: int = 1, page_size: int = 10) -> TradingWSResponse` | Execution log of one conditional order (``fco.orderbook``). |
| `fco_status_history` | `(fco_id: str) -> TradingWSResponse` | State transitions of one conditional order (``fco.statusHistory``, ``fco:get``). |
| `list_fco` | `(account_no: str, fco_id: str \| None = None, type: FCOTypeLike \| None = None, process_status: FCOStatusLike \| None = None, symbol: str \| None = None, side: OrderSide \| str \| None = None, from_date: str \| None = None, to_date: str \| None = None, page_index: int \| None = None, page_size: int \| None = None) -> TradingWSResponse` | List conditional orders (``fco.list``), optionally filtered. ``from_date``/``to_date`` are dates only (``YYYY/MM/DD``): a time raises ``ValidationError`` before sending. |
| `place_batch_orders` | `(orders: list[BatchPlaceOrderItem]) -> BatchOrderResponse` | Typed form of ``batch_new_orders`` (``order.batchNew``): same input, same frame. ``success=True`` on an item only means the server received the order; the outcome arrives as ``order.<account>`` events. |
| `place_fco` | `(params: GTDParams \| StopParams \| TrailingStopParams \| OCOParams \| BullBearParams) -> FCOPlaceResponse` | Place a conditional order (``fco.place``) from the same params classes as REST. |
| `place_order` | `(account_no: str, symbol: str, side: OrderSide, quantity: int, price: PriceLike, order_type: OrderType, client_request_id: str \| None = None) -> PlaceOrderResponse` | Place an order (``order.place``). |
| `query_account_balance` | `(account_no: str) -> TradingWSResponse` | Cash balance (``query.accountBalance``, scope ``tradingws:accountBalance:get``). |
| `query_max_buy_sell` | `(account_no: str, symbol: str, price: PriceLike \| None = None) -> TradingWSResponse` | Maximum buy/sell quantity (``query.maxBuySell``, scope ``tradingws:maxBuySell:get``). |
| `query_order_book` | `(account_no: str, from_date: str \| None = None, to_date: str \| None = None, symbol: str \| None = None, order_status: str \| None = None, page_index: int \| None = None, page_size: int \| None = None) -> TradingWSResponse` | Order book of an account (``query.orderBook``, scope ``tradingws:orderBook:get``). ``from_date`` and ``to_date`` are REQUIRED (``YYYY/MM/DD``) despite the ``None`` defaults: a missing or blank value raises ``ValidationError`` before anything is sent. |
| `query_position` | `(account_no: str, query_summary: bool = True) -> TradingWSResponse` | Positions of an account (``query.position``, scope ``tradingws:position:get``). |
| `query_ppmmr_account` | `(account_no: str) -> TradingWSResponse` | Purchasing power (``query.ppmmrAccount``, scope ``tradingws:ppmmrAccount:get``). |
| `subscribe_order_events` | `(account_no: str) -> None` | Subscribe to ``order.<account>`` events (order status, fills) on this socket. |
| `subscribe_order_events_with_ack` | `(account_no: str, timeout_ms: float \| None = None) -> SubscribeAckResult` | Subscribe to ``order.<account>`` events and WAIT for the server's ack. ``status`` is only ``ok``/``error`` (else ``TradingWSError``, ``error_code`` ``SUBSCRIBE_ERROR``); no ack in time raises ``WebSocketError``; a partly refused ack is still ``ok`` (see ``partial``/``rejected``). Do not call it from ``on_event``. |
| `subscribe_portfolio_events` | `(account_no: str) -> None` | Subscribe to ``portfolio.<account>`` events (derivative position updates). |
| `subscribe_portfolio_events_with_ack` | `(account_no: str, timeout_ms: float \| None = None) -> SubscribeAckResult` | Subscribe to ``portfolio.<account>`` events and WAIT for the server's ack (same rules as ``subscribe_order_events_with_ack``). |
| `unsubscribe_all_events` | `() -> None` | Drop every trading subscription of this socket (``UNSUBSCRIBE`` with no topics). |
| `unsubscribe_order_events` | `(account_no: str) -> None` | Remove a subscription made with :meth:`subscribe_order_events`. |
| `unsubscribe_portfolio_events` | `(account_no: str) -> None` | Remove a subscription made with :meth:`subscribe_portfolio_events`. |

Properties and callbacks (assign a function to `on_*`):

| Name | What it is |
|---|---|
| `client` | The underlying socket client: set ``client.on_event`` to receive events and acks; ``client.subscribe_with_ack(channel, topics, timeout_ms=None) -> SubscribeAckResult`` waits for the ack |
| `last_close_info` | Close code + reason (``CloseInfo``) of the last server-side close (``None`` before the first). |
| `on_close` | Callback ``f(CloseInfo)`` called once when the server (or the network) ends the connection (1006 = dropped without a close frame, 1005 = close frame without a status). Not called for your own ``close()`` or when the handshake is refused. A coroutine function runs on the async service only. |
