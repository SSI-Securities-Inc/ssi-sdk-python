# Changelog

All notable changes to `ssi-sdk`. The version lives in `ssi_sdk/_version.py`.

Items marked **BREAKING** change behaviour callers may depend on; the rest are additive or fixes.
Renamed members keep their old name as a read-only alias that emits `DeprecationWarning`, except the
duration renames in 3.3.0 (see the table below): they have no alias on purpose, because `timeout=30`
would silently become 30 ms instead of 30 s.


## 3.4.3 - 2026-12-29

### Changed
- **DEFAULT CHANGE: the sync stream client no longer requires a pong in time.** `WebSocketClient` still sends a WebSocket ping every
  20 s, on a clock and whether or not the previous pong is back, but a late or missing pong alone no longer drops the connection.
  The connection is treated as lost only after 60 s without any frame from the server (data, pong or ping); time spent inside your
  callbacks does not count, and the count starts again when the callback returns. Then the client logs
  `WebSocket error: WebSocketTimeoutException`, calls `on_close` once (code 1006) and reconnects when `auto_reconnect` is on. A dead
  link is therefore noticed after about 60 s. `WS_PING_TIMEOUT_MS` is removed and `WS_IDLE_TIMEOUT_MS` added (both internal, not
  settable through `Config`). The async client and the trading WebSocket are unchanged.

### Fixed
- The sync stream client could disconnect and reconnect while callbacks were slow or messages were queuing up: the pong is read
  on the same thread as the data, so it could miss the 10 s deadline on a healthy connection. Note that a server may still close a
  connection whose client is too slow to answer its pings: keep callbacks short and hand heavy work to another thread or a queue.


## 3.4.2 - 2026-12-07

This release changes some **default behaviour** (see "Changed", marked **DEFAULT CHANGE**) and makes several
parsers fail closed. Everything else is additive or a fix. Nothing was run against the live server.

### Upgrade notes (from 3.3.2)
Two public names were removed, `download_ohlc_1minute` and `download_ohlc_1day` (they only ever raised `NotImplementedError`; see Removed): a call now
raises `AttributeError`. Nothing else was removed or renamed, and every new parameter is optional and last, so other code written for
3.3.2 still imports and runs. These behaviour changes can still break it; check your code before upgrading (details below):
- Data API (`get_ohlc_*`, `get_securities_summary*`, `get_master_data*`, `get_corporate_actions*`, index and board methods): a body with
  an error `code` now raises `APIError` instead of giving `[]` or the rows. Do not read an empty list as "error".
- `Position.equity` / `Position.derivative` are never `None`: `get_equity_positions` returns `[]` and `get_derivative_positions` an empty
  `AllDerivativePosition`. Replace `is None` checks with checks for empty.
- Dates are checked before anything is sent and a wrong value raises `ValidationError`: `query_order_book` (trading WebSocket) needs both
  `from_date` and `to_date`; `get_fco_by_date` / `list_fco` take a date without a time; `get_index_summary_historical` /
  `get_board_summary_historical` take only a real `YYYY/MM/DD` date.
- Field values and types: `order_id` of `PlaceOrderResponse` / `ModifyOrderResponse` / `CancelOrderResponse` is always `str` (`""` for null,
  `"123"` for a JSON number); `FCOOrder.order_id` is `""` instead of `"None"`; `notify_id` 0 gives `"0"`; `FCOOrderUpdateMessage.price`
  defaults to `"0"`; `BatchOrderResult.success` is `True` only for the JSON `true`.
- Topic filters: a symbol longer than 64 characters is refused before sending.
- Also check code that reads `FCOStatus.TRIT` as "in progress" (it means triggered, then cancelled) and code that uses
  `ServerErrorCode.from_value(x) is None` to find an unknown code (six more codes are known now).
- Runtime risk: **REST GET requests are retried by default** on 502 / 503 / 504, connection errors and timeouts: up to 4 calls and up to
  15 s of extra waiting, and each retry uses the rate limit. POST / PUT / DELETE / PATCH (orders, transfers, authentication) are not
  retried. If you already retry in your own code or need a short total timeout, pass `max_get_retries=0`; a 429 on a GET is still
  waited out and re-sent up to 3 times even then (see Changed).
- Trading WebSocket signing (see Changed): the default `signature_encoding="auto"` now signs as hex from the first command and no longer
  re-sends a command whose signature the server refused; you get `TradingWSError` (401006 / 401008 / 401013) at once. If you pass
  `signature_encoding="base64"` and every signed command fails this way, switch to `"auto"` or `"hex"`. Code that relied on the SDK
  re-sending a refused command must handle the error itself; check the order book before placing again.
- Before production, test the sync stream client (new ping) and the sync trading WebSocket (new read path, see Changed) against UAT.

### Added
- **REST GET retry setting `Config.max_get_retries`** (see the DEFAULT CHANGE under Changed): integer 0-10, default 3
  (`None` means "not set" and gives 3), `0` turns it off. Anything else (not an `int`, including `bool`, `float` and `str`;
  negative; above 10) raises `ValidationError` when the `Config` is built or when you assign the attribute; the message
  never contains the value, and a rejected assignment keeps the old value.
- **`ForbiddenError`** (extends `AuthenticationError`, exported from `ssi_sdk`): raised for HTTP 403 on REST and for a
  `{"code":403}` refusal on the stream WebSocket. Code that catches `AuthenticationError` still catches it; 401 is
  unchanged. The trading WebSocket keeps `TradingWSError` (its status is 403), so existing `except` blocks keep working.
- **`Config.accept_language` (opt-in)**: one language tag (`"vi"`, `"en"`, `"en-US"`: ASCII letters, digits and `-`, at most 35
  characters). When set, every REST request carries one `Accept-Language` header; the server looks for `vi` and otherwise
  answers in English. Default `None`: no header (`""` also means not set). Any other value (spaces, control characters,
  CR/LF, `,`, `;`, `=`, `_`, `*`, non-ASCII, not a `str`) raises `ValidationError` when the `Config` is built or assigned; the
  message never contains the value. Not sent on the stream or trading WebSocket, and 403 / 429 messages are always English.
  Example: `Client(accept_language="vi")`.
- **Close information (`CloseInfo`, `on_close`, `last_close_info`)**: `CloseInfo(code, reason)` is a frozen dataclass exported from
  `ssi_sdk`. `stream.streaming` (the `Stream` / `AsyncStream` facade) and `TradingWSService` / `AsyncTradingWSService` (also the transport clients
  `WebSocketClient`, `AsyncWebSocketClient`, `TradingWSClient`, `AsyncTradingWSClient`) have an optional `on_close(info)` callback
  and a read-only `last_close_info` (`None` before the first close). `on_close` is called once each time the server (or the
  network) ends the connection.
  - It is **not** called for a close you start yourself (`disconnect()` / `close()`, also not for a late close-frame echo), nor for
    the close the stream client makes itself to re-open the socket with a new token (proactive token refresh), and
    **not** called when the server refuses the connection during the handshake (HTTP 403, or a close 1008 sent as the
    refusal): then the error you get is `AuthenticationError`, `ForbiddenError` or `TradingWSError`.
  - `code` is an `int`: 1006 when the socket drops without a close frame, 1005 for a close frame without a status code. `reason`
    is the server's short text, cleaned (control and format characters removed, at most 120 characters / 123 UTF-8 bytes, never
    `None`); it is informational, not a contract.
  - A coroutine function as `on_close` runs on the async clients; on a sync client it is not run (the coroutine is closed).
  - A trading command still waiting when the server closes the socket fails with the same `WebSocketError`, whose message now
    ends in `(code 1008, reason "...")`. Logs: 1000/1001 at info, any other code at warning (code and short reason only);
    the two older "connection closed" lines are now debug. Reconnect behaviour is unchanged.
  - The sync stream client now reads the close frame that `websocket-client` 1.9.0 hands to its error callback (it passes
    `(None, None)` to the close callback), so the stream no longer logs `WebSocket error: ABNF` when the server closes the socket.
```python
from ssi_sdk import CloseInfo

def on_close(info: CloseInfo) -> None:
    print("closed", info.code, info.reason)   # do not parse info.reason

stream.streaming.on_close = on_close          # stream (sync and async)
ws.on_close = on_close                        # ws = trading_ws(auth) or await async_trading_ws(auth)
```
- **Trading WebSocket subscribe with acknowledgement**: `subscribe_with_ack(channel, topics, timeout_ms=None)` on
  `TradingWSClient` / `AsyncTradingWSClient`, and `subscribe_order_events_with_ack(account_no, timeout_ms=None)` /
  `subscribe_portfolio_events_with_ack(account_no, timeout_ms=None)` on `TradingWSService` / `AsyncTradingWSService`. They wait
  for the server's ack and return `SubscribeAckResult(method, channel, status, message, subscribed, rejected, partial, unparsed)`;
  `SubscribeAckResult` and `RejectedCategory` are exported from `ssi_sdk` (not from `ssi_sdk.models`).
  - `status` is only `ok` or `error` (ASCII case-insensitive, trimmed, at most 32 characters, returned in lower case). `error`, or
    any other value (missing, empty, not a string, too long, control characters, `denied`...), raises `TradingWSError` with
    `error_code == "SUBSCRIBE_ERROR"`. No ack within `timeout_ms` (default `request_timeout_ms`) or a close while waiting raises
    `WebSocketError`.
  - `message` is built by the SDK from the parts it recognised (for example `Subscribed to 2 topic(s). Denied (account): 1 topic(s)`),
    not the server's text, because the server writes topic names (account numbers) into that text. Use `subscribed`, `rejected`
    and `partial` instead of reading `message`. `unparsed` is `True` when part of the server text was not recognised and was
    dropped: treat the result as incomplete and check the subscription another way.
  - A partly refused subscribe still has `status == "ok"`: check `partial` and `rejected` (a list of `RejectedCategory`; categories
    `Invalid`, `Denied (scope)`, `Denied (account)`, `Rejected (subscription limit reached)`). Topic names are never in the
    result, the error or the log.
  - Calls run one after another (the ack has no `id`). Do not call them from inside `on_event`. The existing `subscribe*` methods
    are unchanged and do not wait. See Known limitations.
  - While a `subscribe_with_ack` call (or one of the two service methods) waits, the ack that matches its method and channel is consumed
    by that call and is **not** passed to `on_event`. Other frames, the acks of the existing `subscribe*` methods and an ack that arrives
    after the wait has ended still reach `on_event` as before (unless the next call on the same channel takes it, see Known limitations).
```python
ack = await trading_ws.subscribe_order_events_with_ack("ACC-DEMO-1", timeout_ms=5000)
if ack.partial:
    ...   # part of the topics was refused: look at ack.rejected, e.g. RejectedCategory("Denied (account)", 1)
```
- **Trading WebSocket batch with types**: `place_batch_orders(orders)` and `cancel_batch_orders(orders)` on `TradingWSService` /
  `AsyncTradingWSService` return `BatchOrderResponse` (`batch_request_id`, `results[]` with `client_request_id`, `order_id`,
  `status`, `success`, `error_code`, `error_message`, `client_cancel_id`). `success=True` only means the server accepted the order;
  the final state of each order arrives in the order events. A missing, null or unexpected `results` gives an empty list.
  `batch_new_orders` / `batch_cancel_orders` are unchanged and still return the raw `TradingWSResponse`. See Changed for the
  stricter `success` parsing that REST shares.
- **`fco_order_book(fco_id, page_index=1, page_size=10)`** on the trading WebSocket (sync and async) takes optional paging, with the
  same defaults as before. A value that is not an integer >= 1 (also a `bool`, or above 2**53-1) raises `ValidationError` before
  anything is sent. The SDK sets no upper bound for `page_size` (the server validator has none).
- `PortfolioService` / `AsyncPortfolioService`: the four position methods take `query_summary` (default `True`, must be a `bool`),
  and `get_today_orders` / `get_historical_orders` take `symbol` and `order_status` (not sent when empty). The values go to the
  server as given. The new parameters are last, so old calls are unchanged.
- `PortfolioMessage.notify_id` and `connection_id` (text; `""` when missing or null; `notifyId` 0 gives `"0"`).
- `FCOCancelResponse.username` (text; `""` when missing). It is left out of `repr()` / `str()`; do not log it.
- Trading WebSocket: `TradingWSResponse.server_processing_time` (milliseconds, `None` when missing or not a finite number; only on the
  direct reply to a command). `TradingEvent`, `TradingEventKind` are exported from `ssi_sdk`; `TradingEvent.from_frame(frame)` turns a
  broadcast frame `{channel, topic, data}` into an event with `kind` `order`, `portfolio` or `unknown`. `topic` and `data` are left out
  of `repr()` (the topic holds an account number). `on_event` still receives the raw dict.
- `StreamingType.FCO_ORDER` (`"fcoEvent"`). Import `StreamingType` from `ssi_sdk.enums` (`from ssi_sdk.enums import StreamingType`); it is not exported from the top-level `ssi_sdk` package.
- `ServerErrorCode` members for six codes: `REFRESH_TOKEN_WRONG_TYPE` (401106), `REFRESH_TOKEN_MISSING_JTI` (401107),
  `REFRESH_TOKEN_MISSING_KEY_ID` (401108), `REQUEST_CANCELLED` (499), `TOKEN_CLIENT_ID_MISMATCH` (500100) and
  `TOKEN_SCOPES_CLAIM_MISSING` (500101); `ServerErrorCode.from_value(...)` now recognises them (it returned `None` before). The names
  come from the English `msg` of the server's error-code mapping. The meaning of these numbers is **not the same on every API**: the
  mapping files of Data.Api and Portal.Api give 401106-401108 the meaning "trading OTP invalid / expired / device token missing",
  and 500100 / 500101 are "internal error at the trading engine / order router" there. The refresh-token meaning is only confirmed
  where the code is raised (the auth refresh route). On REST, 499 arrives as HTTP 400 with `code` 499; on the trading WebSocket the
  frame status is 499. Branch on the code number and the API, not on the name alone. The meaning is not confirmed by the server team.
  401106-401108 are part of `REFRESH_REAUTH_CODES` (they need a new OTP); 499 and 5001xx do not change how the SDK maps or retries errors.
- `EquityAccountBalance` has five flags: `has_interest_loan`, `has_overdue_fee_loan`, `has_advance_cash_t0`, `has_advance_cash_t1`,
  `has_dividend`. For equity accounts the server currently sends `interestLoan`, `overdueFeeLoan`, `advancedCashT0`, `advancedCashT1`
  and `dividend` as `null` (or leaves them out), and the numeric attributes then read `0.0`, the same as a real 0. A flag is `True`
  only when that response carried a number, so use it to tell "0" from "not provided". Types and defaults of the numbers are unchanged.
- **41 text fields `<name>_raw: str`** (at the end of each dataclass) on `OHLCData` (6, including `volume_raw`), `MarketIndexSummary`
  (14), `SecuritiesInfo` (6) and `SecuritiesSummary` (15), for example `open_price_raw`, `index_value_raw`, `i_nav_raw`: the decimal
  exactly as the Data API sent it (`""` when missing or null; a JSON number becomes the text of that number). The existing number
  fields are unchanged and approximate; use `Decimal(x_raw)` when you need exact decimals. There is no `_raw` for the integer count
  fields, `MasterData`, or `SecuritiesSummary.ceiling` / `floor` / `ref_price`. A JSON number the server wrote with more digits than a
  `float` holds is already rounded by `json.loads`, so use the text values.
- **OHLC file download (Parquet): four new methods** on `MarketDataService` and `AsyncMarketDataService` (async: `await`):
  `download_ohlc_by_date(symbol, timeframe, date, dest_dir, *, overwrite=False, limits=None)`,
  `download_ohlc_by_range(symbol, timeframe, from_date, to_date, dest_dir, *, overwrite=False, limits=None)`,
  `download_ohlc_by_year(symbol, timeframe, year, dest_dir, *, overwrite=False, limits=None)` and
  `download_ohlc_daily_history(symbol, dest_dir, *, overwrite=False, limits=None)`. The SDK asks the server for the file links
  (`GET data/file`), then downloads each file (`GET data/download`) one after the other, and returns `list[OHLCFile]`.
  - `timeframe` is `1m` or `15m` for the first three methods; `1d` is refused and is served by `download_ohlc_daily_history` (the whole
    history in one file `<SYMBOL>.parquet`). `date` / `to_date` / `year` in the future are refused; the current year is cut at today (UTC+7).
  - Files are returned whole: weekly for 1m, monthly for 15m, so a file can hold days outside the range you asked for. The SDK does not read
    Parquet; filter the files yourself. No data gives `[]`.
  - `overwrite=False` (default) keeps a file already on disk, including the current week / month, which may then lack the newest data; use
    `overwrite=True` to refresh. The first failure stops the call and nothing partial is returned; finished files stay, and a rerun with
    `overwrite=False` continues. Files are written through a `.part` file (a killed process can leave one) with mode `0600` (effective on Unix).
  - **`OHLCFile`** (`ssi_sdk.models`): `path`, `symbol`, `timeframe`, `period_start`, `period_end`, `size_bytes`, `already_existed`. It holds no
    download link and no token.
  - **`DownloadLimits`** (`ssi_sdk.models`), passed as `limits=` per call or set as `download_limits` on the service: `max_file_bytes` (2 GiB),
    `max_requests` (60) and `file_deadline_s` (1800 s for the whole file, all tries together; when it runs out the call fails and is not retried).
    `max_attempts` and `chunk_size` are internal.
  - **`Config.download_hosts`** (default `()`): hosts besides the `api_url` host that a download link may use, needed only when the file server is
    on another host. Entries are `host` or `host:port` (ASCII, at most 16); an IP literal is accepted only when listed. A bad value raises
    `ValidationError` when the `Config` is built or assigned, without echoing it.
  - Security: the link carries a one-time token, so it is never logged, printed or returned. The access token is sent only to an https link on the
    `api_url` host or a `download_hosts` host (an http link only when `api_url` itself is http, for local testing); other links raise `APIError`. Redirects are not followed. A TLS error is not retried. Errors:
    `ValidationError` for bad input or a local destination problem, `APIError` for network, server, link and deadline errors; server codes
    403214 (one new link, then `ForbiddenError`), 429212 (wait, same link), 404214 (no retry) and 503207 (new link, retry) are handled as described
    in `README.md` section 3.1b.
  - **Not checked against the live server.**
- **DEBUG log of REST calls.** With `log_level="DEBUG"`, every REST call writes one request line and one response line to the `ssi_sdk`
  logger (method, path, masked query, headers, masked body, status, time in ms and size; a request or trace id shows only inside the headers, when
  the server sends one). Secrets are masked before the text reaches any logger: `Authorization` shows `Bearer [redacted]`; passwords, API keys and secrets,
  tokens, OTP / PIN, signatures, cookies, `clientId`, `deviceId`, `username`, `dataLink`, `transactionId` and `accountName` are hidden; account numbers keep their last 3
  characters (`***789`); the body of an authentication call is never shown; `code` is hidden only in the request body of trading calls;
  business data (prices, volumes, symbols, balances, order ids) is not masked. A field that cannot be masked shows
  `[redacted: unable to log body]` (fail closed); text is cut at 4096 bytes after masking. A multi-request OHLC download prints every
  request, tagged `[seg i/N]`, `[file k/M]` and `try=k`; the file download step prints metadata only (no content, link or file name).
  At any other level nothing extra is printed and no masking work is done. **DEBUG logs contain business data such as order contents and
  balances even though secrets are masked; do not enable DEBUG in production, and treat DEBUG logs as sensitive.** The masking is by
  pattern and has known limits (see `AGENT.md` section 2.4).
- `X-Signature` and every header whose name contains key, token, secret, signature or session are now hidden in the DEBUG logs of `httpx`
  and `httpcore`; the account and identity values of a
  URL query are hidden there too.

### Changed
- **DEFAULT CHANGE: REST GET requests are retried by default (sync `RestClient` and `AsyncRestClient`).** A GET is now retried up to
  3 times (at most 4 calls) on HTTP 502 / 503 / 504, on network-level connection errors (not TLS / certificate errors) and on request
  timeouts. The wait grows from 0.5 s with up to 25% jitter, at most 5 s per retry and 15 s in total; a valid `Retry-After` on
  502 / 503 / 504 is honoured up to 10 s (whole seconds, or an exact HTTP date such as `Sun, 06 Nov 1994 08:49:37 GMT`; any other
  form, including RFC 850 and asctime dates, is ignored and the normal wait is used; a `Retry-After` of `0`, an HTTP date in the past or now, or a value of more than 86400 s (one day) is also ignored and the normal wait is used; a usable value is clamped to 10 s). There is no retry for POST, PUT, DELETE and
  PATCH (orders, transfers, authentication), for any 4xx, for 500, for 429 (which keeps its own wait) or for a cancelled call.
  Timeout retries of a GET now share this budget: `max_retries` (default 5) no longer lets a GET retry more than `max_get_retries`
  times, which lowers the default number of GET timeout retries from 5 to 3, and one timeout wait is now capped at 5 s (it was 2, 4,
  8, 16 and 32 s with no cap). A timeout retry keeps the wait from `retry_delay_ms` (2 s, 4 s, 5 s by default) with no jitter.
  `max_get_retries=0` turns off all GET retries, timeouts included. A 429 is not part of this budget and is handled as in 3.3.2,
  also with `max_get_retries=0`: a GET that gets 429 waits (the `Retry-After`, otherwise 1 s doubling) and is sent again up to 3 times
  (`RATE_LIMIT_MAX_RETRIES`); a wait above 30 s (`RATE_LIMIT_MAX_WAIT_MS`) is not taken and `RateLimitError` is raised. Each retry goes through the rate limiter and logs
  `GET retry n/N after HTTP 503: waiting X ms` at warning level (no URL, query, header or token). If your application needs a short
  total timeout, plan for up to 4 calls plus up to 15 s of waiting, or pass `max_get_retries=0`. A `max_get_retries` above 6 without a
  `Retry-After` will not reach that many retries because of the 15 s total. A non-GET request sent with an explicit `retry=True` (the
  SDK's own services do not use it) behaves as before: it replays timeouts only, with the old waits.
- **DEFAULT CHANGE (fail closed): Data API responses with an error `code`.** `get_ohlc_*`, `get_securities_summary*`,
  `get_master_data*` and `get_corporate_actions*` no longer treat a body whose `code` is not 200 or 204 (compared after trimming) as a
  valid result: they raise `APIError` even when `data` holds rows or is empty. For example `{"code":500}` without data used to return
  `[]` and now raises. The index and securities-by-board methods (`get_indexes*`, `get_index_summary*`, `get_board_summary*`,
  `get_securities_info*`) follow the same rule. Usually the transport already raises for such a body when it carries `msg` /
  `message`, so this mostly affects bodies without a message. `{}`, `{"data":null}`, `{"data":[...]}`, `{"code":200}`,
  `{"code":204}` and a bare HTTP 204 are unchanged (an empty list, or the rows).
- **DEFAULT CHANGE: `Position.equity` and `Position.derivative` are never `None`.** When the account has no such section (or the server
  sends an empty object), `Position.equity` is `[]` and `Position.derivative` is an empty `AllDerivativePosition`.
  `get_open_derivative_positions` / `get_closed_derivative_positions` return `[]` instead of raising `AttributeError`. Code that
  tests `position.equity is None` or `position.derivative is None` is no longer correct: test for empty instead.
- **DEFAULT CHANGE: the sync stream client now sends a WebSocket ping.** `WebSocketClient` (`websocket-client`) sends a ping every
  20 s and treats the connection as lost when no pong arrives within 10 s (it sent none before, so a half-open socket was not
  noticed). On a lost pong the socket closes and the client reconnects as usual when `auto_reconnect` is on. The values are fixed
  inside the SDK (`WS_PING_INTERVAL_MS`, `WS_PING_TIMEOUT_MS`), not settable through `Config`. The async client is unchanged (the
  `websockets` defaults, 20 s / 20 s).
- **Topic filter `a-b` is a list of symbols, not a range.** `trade.ACB-SSI-HPG@tick` subscribes to ACB, SSI and HPG. A list holds at most 100
  distinct symbols, each 1 to 64 letters, digits or `_`, and every symbol counts as one of the server's 100 subscriptions per
  connection. A list cannot be used with the `@*` interval (use one index or board code, `trade.VN30@*`). For `order` and
  `portfolio` the filter is `*` or one account key and is never split on `-`. Index candle topics (`trade.index.VN30@1m`, with `@tick`,
  `@1m` or `@5m`) accept a list of specific indexes (still not `*`). The SDK now accepts lists and `_`, and refuses before sending: a 101st
  symbol, a symbol longer than 64 characters, a character other than letter / digit / `_`, and a list with `@*`. A comma is still
  refused (pass each symbol to `build_topics`). The error message of an invalid topic filter no longer repeats the filter.
- **Subscribe acknowledgements:** when the server answers a subscribe or unsubscribe with `ok` but refused part of it (`Invalid`,
  `Denied`, or `Rejected (subscription limit reached)`), the SDK logs one warning with the category and count only (no topic names, no
  server text), on the sync and async stream clients; `Rejected (subscription limit reached)` is also recognised on error acks. No new event
  or callback.
- **After a reconnect** the SDK re-sends only what is still subscribed: an unsubscribe without topics clears that channel, topics
  and channels that differ only in letter case count as one, and at most 100 topics are re-sent (the server's per-connection limit),
  with a warning when more were remembered. The subscription book is now thread-safe (it could raise
  `RuntimeError: dictionary changed size during iteration` on the sync client).
- **`fco.list` takes dates only.** `get_fco_by_date` (REST) and `list_fco` (WebSocket), sync and async, accept `YYYY/MM/DD`. A `from_date`
  or `to_date` that carries a time (`2026/12/01 00:00:00`) now raises `ValidationError` before any request or frame is sent (the server
  answers 400213 anyway; the SDK does not cut the time). `None` still means no filter, and an empty string is still rejected. Creating an
  FCO still needs `YYYY/MM/DD HH:MM:SS`.
- **`query_order_book` needs `from_date` and `to_date`.** On `TradingWSService` / `AsyncTradingWSService`, a missing, `None`, empty,
  whitespace-only or non-`str` value now raises `ValidationError` before anything is sent (the server answered 400004). The signature is
  unchanged (the defaults are still `None`) and the format is still `YYYY/MM/DD`; `symbol`, `order_status`, `page_index` and
  `page_size` stay optional.
- `get_index_summary_historical` and `get_board_summary_historical` (sync and async) check `trading_date` locally and raise
  `ValidationError` before any request when it is not a real date in `YYYY/MM/DD` form (exactly four, two and two digits; the server
  answers 400213 for the same input). An empty value still raises the "required" error.
- **Batch models are stricter, on REST and WebSocket.** `BatchOrderResult.success` (the `success` of each item in
  `BatchOrderResponse.results`) is `True` only for the JSON boolean `true`; the text `"false"`, the number 1, `"true"`, null or a missing
  value all give `False`. `BatchOrderResponse.from_dict` no longer raises when it is given something that is not a dict (it gives an
  empty response).
- `SubscribeAckResult.status` and the ack of `subscribe_with_ack`: see Added (only `ok` / `error`).
- **`order_id` is always text (type change).** `PlaceOrderResponse.order_id`, `ModifyOrderResponse.order_id` and
  `CancelOrderResponse.order_id`, as built by `from_dict` from a server reply, are always `str`: a JSON number becomes its text (3.3.2 gave
  the `int`, for example `123`, now `"123"`), except the number `0`, which gives `""` like a missing id; null or a missing value gives `""`
  (it was `None`). Code that compares `order_id` with an
  `int` or tests `order_id is None` must change (test `if not order_id`). Whether the server sends the id as a number or as text was not
  checked. See also Fixed.
- **`ServerErrorCode.from_value` knows six more codes.** For 401106, 401107, 401108, 499, 500100 and 500101 it now returns the new members
  (see Added) where 3.3.2 returned `None`. Code that uses `from_value(code) is None` to spot an unknown code takes the other branch for these six.
- **DEFAULT CHANGE: trading WebSocket `signature_encoding="auto"` signs as hex and never re-sends a command (sync `TradingWSClient` and
  async `AsyncTradingWSClient`).** In 3.3.2 `"auto"` (the default) signed as base64 first and, when the server refused the signature
  (401006 / 401008 / 401013), sent the same `order.*` / `fco.*` command again once as hex and remembered the encoding that worked. A
  second frame for one order call risked a duplicate order. Now `"auto"` signs every command as hex from the first frame (the same as
  `"hex"`; the server verifies hex signatures), and in every mode a refused signature raises `TradingWSError` at once with the server's
  status and code: exactly one frame is sent, for every command (place, amend, cancel, batch, FCO). The error message says how the
  command was signed and that it was not re-sent; it never contains the signature or the key. `"base64"` and `"hex"` still sign as
  before. `signature_encoding` keeps its name and values. REST signing is unchanged (hex, one request, no re-send on a refused signature).
- **The sync trading WebSocket reads frame by frame.** `TradingWSClient` now reads a `websocket-client` socket with `recv_data_frame()` under
  the socket's `readlock` (in `_recv_text`) instead of `recv()`, so it can see the server's close frame (the code and reason for `on_close` /
  `last_close_info`). This is the read path of every frame on the sync trading WebSocket. It has not been run against the live server and was
  checked only with `websocket-client` 1.9.0: run a regression test against UAT before production.
- **Backoff exponents are capped.** `reconnect.backoff_delay`, the 429 wait (`_rate_wait`) and `retry_async` / `retry_sync` no longer
  overflow for a very large attempt number. An invalid attempt (`None`, NaN, not a number, negative) counts as 0 and a fraction is cut.
  For attempts up to 1023 the reconnect delay is bit-for-bit the same as before.
- The docstring of `Auth.refresh` lists every "refresh token is dead" code (`REFRESH_REAUTH_CODES`: 401101-401104, 401106-401108), not
  only 401101 and 401103.
- `FCOInfo.client_id` and `FCOOrderUpdateMessage.username` use `repr=False`: they identify a person and no longer show in `repr()` /
  `str()`. The values are still readable as attributes, and `dataclasses.asdict()` / `vars()` still contain them.
- **Security: an error of the OHLC file listing step (`GET data/file`) carries less of what the server sent.** `response_body` is now only
  `{"code": ..., "msg": ...}` (or `None`), with `msg` cleaned (`token=...`, `Bearer ...` and links hidden, control characters replaced by
  a space, cut at 200 characters); the server `code` is kept only when it matches `[0-9A-Za-z_-]{1,16}` (this holds for `error.code` and `response_body`; `str(error)` is cleaned only of `token=...`, `Bearer ...`, links and control characters, so it can still show the raw server `code`); `error.headers` keeps only
  `retry-after` (lower case); `__cause__` and `__context__` are cleared; a body nested too deep to parse (`RecursionError`) gives an
  `APIError` with the fixed message "The file listing could not be read". Do not rely on other fields of `response_body` or on other
  headers of such an error.

### Fixed
- Bare HTTP 204 (the client sees `{}`), `{"data": null}` and `{"data": [...]}` from `get_indexes`, `get_index_summary*` and
  `get_board_summary*` / securities-by-board now give an empty list or the rows instead of `APIError("Unexpected response format")`.
  A body that carries an error `code` (not 200 / 204) still raises, even when `data` is a list or empty.
- `OrderStatusMessage.notify_id` and `OrderMatchMessage.notify_id` give `"0"` when the server sends `notifyId` 0 (they gave `""`); a missing
  or null `notifyId` still gives `""`. `FCOOrderUpdateMessage.price` defaults to the string `"0"` (it was the integer `0`) when the frame has
  no `price`, as the server does. Code that tests `notify_id == ""` to detect "0" must change.
- `PlaceOrderResponse.order_id`, `ModifyOrderResponse.order_id`, `CancelOrderResponse.order_id` and `FCOOrder.order_id` are always `str`: `""`
  when the server sends `orderId: null` or leaves it out (before: `None` for the three order responses, and the text `"None"` for
  `FCOOrder`). Valid ids are unchanged; a numeric id becomes its text, except `orderId` 0, which gives `""` (unlike `notify_id`).
- The reconnect supervisor and the timeout retry no longer die with `OverflowError` for an attempt number of 1024 or more (see Changed).
- The wait after a 429 refusal frame on the stream WebSocket (`reconnect.rate_limit_wait`, sync and async clients) is now clamped to
  [30 s, 3 min] (`WS_RATE_LIMIT_MAX_WAIT_MS = 180_000` in `ssi_sdk.constant`, next to `WS_RATE_LIMIT_BACKOFF_MS = 30_000`). `retryAfter`
  is read first, then `retry_after`: a value that is negative, NaN, a `bool` or cannot be read as a number (including an integer too large
  for a float, such as `10**400`) is skipped and the other key is tried; with no usable value the wait is 30 s. Positive infinity is not
  skipped: it is taken as the value (so a `retry_after` next to a `retryAfter` of infinity is not read) and gives the 30 s floor. A 429
  without `retryAfter` still waits 30 s. Before, such an integer made `classify_rejection` raise
  `OverflowError` and a very large value made the async client sleep for days and the sync client raise `OverflowError` in
  `threading.Event.wait` (Windows): the stream stopped or stalled silently (no `failed` state, `last_error` `None`, no reconnect).
- The wait before the stream's proactive token refresh (the socket is re-opened with a new token 60 s before the expiry, sync and async
  clients) is capped at 24 h (`WS_TOKEN_REFRESH_MAX_WAIT_MS = 86_400_000` in `ssi_sdk.constant`, next to `WS_TOKEN_REFRESH_LEAD_MS`;
  `reconnect.next_refresh_wait`). A refresh further away waits 24 h, then reads the expiry and the clock again and waits for the rest, in
  24 h steps (no reconnect and no new token in between). An expiry that is NaN, infinite or an integer too large for a float now counts as
  unknown, like a missing or 0 expiry: no proactive refresh. A normal expiry (refresh within 24 h) and an expiry already past (refresh
  now) behave as before. Before, such an integer made the supervisor die with `OverflowError` (sync and async), a NaN expiry re-opened the
  socket at once on every connect, and an expiry more than about 49 days away made the sync client's refresh timer raise `OverflowError`
  in `threading.Event.wait` (Windows), so the proactive refresh was lost.
- The stream's proactive token refresh (sync and async clients) now comes at least 30 s after the previous one
  (`WS_TOKEN_REFRESH_MIN_INTERVAL_MS = 30_000` in `ssi_sdk.constant`, monotonic clock). Before, an expiry still past or inside the 60 s
  lead right after a refresh made the client refresh the token and reconnect in a tight loop. The first proactive refresh after
  `connect()` and a normal expiry are not delayed, `disconnect()` stops the wait, and 401/403 and 429 handling is unchanged.

### Removed
- **`download_ohlc_1minute` and `download_ohlc_1day`** (sync and async). They were never implemented: they always raised `NotImplementedError`.
  They are gone, with no alias, so a call now raises `AttributeError`. Use the four `download_ohlc_*` methods listed under Added.

### Deprecated
- `SecuritiesInfo.index` and `SecuritiesSummary.ceiling` / `floor` / `ref_price`: documented as deprecated. The server never sends them, so they
  are always `None`; read the ceiling, floor and reference price with `get_master_data()`. Not removed (removal waits for a major version); reading
  them raises no warning.

### Documentation
- `README.md`, `AGENT.md` and `API_METHODS.md` were updated for everything above. The "server has no `data/file`" sentences were wrong: the server
  has `GET data/file` and `GET data/download`. The SDK now supports them through the four `download_ohlc_*` methods listed under Added
  (`download_ohlc_by_date`, `download_ohlc_by_range`, `download_ohlc_by_year`, `download_ohlc_daily_history`); the old `download_ohlc_1minute` and
  `download_ohlc_1day` were removed (see Removed).
- Batch limit: `Config.max_batch_orders` defaults to 20, which is the SDK's own choice. The server's `MaxBatchOrderCount` has a code default of 50 and
  is set per environment; the production value is not confirmed. Docstrings and comments that said "the server's default is 20" were corrected; the
  value 20 is unchanged. Set `Config(max_batch_orders=...)` to match your environment.
- Docstrings: the stream transport no longer claims the server drops frames above 4096 bytes (splitting a subscribe below 4000 bytes is the SDK's own
  precaution), the server does not send `retryAfter`, and a reconnect does not replay missed messages (after `reconnected`, fetch a snapshot over REST).
  `OrderStatusMessage.message` is always the server's `rejectReason` (the text of `errorMessage` is in `error_message`). `IntervalMessage.type` is
  always `DataType.TRADE`, also for index candles. `type` of `FCOListRequest`, `FCOInfo` and `FCOOrder` is described correctly.
- **`FCOStatus.TRIT` has a new meaning in the docstring:** "Triggered Cancelled" (it was triggered, then cancelled), following the server's
  `ProcessStatusEnum` comment. 3.3.2 described it as "Triggered, its order(s) in progress". The value `"TRIT"` is unchanged, but code that
  treats `TRIT` as still running must change. The other `FCOStatus` descriptions are still inferred from the code names.
- Docstrings only, no runtime change: `HeartbeatMessage` now says the ping ack on the data stream has the method `ping_pong` (lower case; the
  trading stream sends `PING_PONG`). `OrderStatusMessage.error_code` is documented as always empty from the server today, so read
  `reject_reason` / `error_message` for the reason of a rejection. `IntervalMessage.open` is documented as `0` when the server leaves it out
  (the docstring said `None`; the code already gave `0` in 3.3.2).

### Notes
- The version is 3.4.2, set in `ssi_sdk/_version.py`; `pyproject.toml` has no version number of its own (it declares `dynamic = ["version"]` and reads it from `_version.py`). Minimum `websocket-client` is still `>=1.7.0`; the close-frame handling was
  checked only with 1.9.0 (`websockets` 13.1 for the async side). With an older `websocket-client` the code and reason should still arrive, but a close
  frame without a status code may then show as 1006 instead of 1005. Not tested.
- `pyproject.toml` keeps the `Programming Language :: Python :: 3.14` classifier that 3.3.2 has (it had dropped out of the 3.4.2 branch and
  was put back). `requires-python` (`>=3.10`) and `dependencies` are unchanged.
- Names of server error codes that share one number (aliases) are unchanged: 400104 (`OTP_SEND_FAILED` / `SYMBOL_REQUIRED`), 401105
  (`INVALID_API_CREDENTIAL` / `TOKEN_WITHOUT_OTP`), 401114 (`PUSH_APPROVAL_PENDING` / `SMART_OTP_PENDING`), 401013 (`SIGNATURE_MISMATCH` /
  `SIGNATURE_INVALID`).

### Known limitations
- The OHLC file download has not been checked against the live server. The Parquet schema (including the time column) comes from the data
  provider; the SDK does not read the files.
- Four pairs of error codes share one value (see Notes), and the six new codes may mean something else on another API: branch on the number and the API.
- `Config.max_batch_orders` (20) is lower than the server's code default (50). The SDK default was not changed: raising a limit on the order path is for the
  person who owns the limit to decide, and the production server value is not confirmed.
- `get_derivative_positions` still has the annotation `-> list[AllDerivativePosition]`, but it returns one `AllDerivativePosition`. Not changed in this release.
- `AccountBalanceRequest.client_id` and `PositionsRequest.client_id` still show in `repr()`.
- `utils/retry.py` has no configured cap: after attempt 30 the timeout retry wait stays flat (a very long wait; it needs a very large `max_retries`). GET
  requests are capped at 5 s per retry by the GET retry above.
- `subscribe_with_ack`: the ack has no `id`, so it is matched by method and channel only. If one call times out, its late ack may be taken by the next call
  on the same channel; after a timeout, wait and check the subscription before subscribing the same channel again. While waiting for an ack, a refusal
  frame from the server (no `id`, with `code` and `msg`) raises `TradingWSError` with the server's text as it is (it may contain a topic name or account
  number) and marks the connection as refused; this is the existing refusal path, not changed. Do not log that message without masking it.
- `on_close` and a refused handshake: if a close 1008 reaches the trading WebSocket before the wait for the 403 refusal frame has ended, `on_close` may still be
  called once, although `connect()` raises `TradingWSError`. The stream client skips it.

## 3.3.2 - 2026-10-20

### Changed - BREAKING: Trading WebSocket is no longer experimental
The Trading WebSocket is now part of the public API and is exported from the package root. The
`ssi_sdk.experimental` module was removed **without an alias or deprecated re-export**: the old import
raises `ModuleNotFoundError`. Names, signatures, defaults and behaviour are unchanged (still an explicit
opt-in call; `Trading`/`Stream` do not connect to it).

- Old: `from ssi_sdk.experimental import trading_ws, async_trading_ws, TradingWSClient, ...`
- New: `from ssi_sdk import trading_ws, async_trading_ws, TradingWSClient, ...`

```python
# before: from ssi_sdk.experimental import trading_ws
from ssi_sdk import trading_ws
ws = trading_ws(auth)
```

### Added
- Corporate actions (`GET /api/v3/data/corporateActions`) as two `MarketData` methods: `get_corporate_actions(symbol=None, language="vn")` for today and
  `get_corporate_actions_historical(from_date, to_date, symbol=None, language="vn")` for a past range (the server allows at most 5 days per request).
  Both fetch every page and return `list[CorporateAction]` (`symbol`, `event_title`, `exright_date`, `record_date`, `issue_date`, `exchange`, `ratio`, all
  strings as the server sends them). Checked on the client before any call: date format, `from <= to`, 5-day span, symbol, language.
  Written from the official API doc; not yet run against the live server.

## 3.3.0 - 2026-10-08

### Changed - BREAKING: every public duration is in milliseconds
All four SDKs now use milliseconds, and every name carries the `_ms` suffix. The old names are gone and
raise `TypeError` (unknown option / keyword). Convert your values: `timeout=30` becomes `timeout_ms=30_000`.

| Old (seconds) | New (milliseconds) | Default |
|---|---|---|
| `Config.timeout` | `Config.timeout_ms` | 60000 |
| `Config.retry_delay` | `Config.retry_delay_ms` | 2000 |
| `Config.otp_poll_interval` | `Config.otp_poll_interval_ms` | 5000 |
| `Config.otp_poll_max_wait` | `Config.otp_poll_max_wait_ms` | 60000 |
| `authenticate/ensure_authenticated(poll_interval=)` | `poll_interval_ms=` | `Config.otp_poll_interval_ms` |
| `streaming.wait(timeout=)` | `wait(timeout_ms=)` | `None` (wait forever) |
| `streaming.ping(interval=)` | `ping(interval_ms=)` | `None` (one ping) |
| `streaming.list_subscription(timeout=5.0)` | `list_subscription(timeout_ms=5000)` | 5000 |
| `trading_ws(request_timeout=)` | `request_timeout_ms=` | 10000 |
| `trading_ws(handshake_grace=)` | `handshake_grace_ms=` | 500 |
| `trading_ws(max_rate_limit_wait=)` | `max_rate_limit_wait_ms=` | 2000 |
| `trading_ws(ping_interval=)` | `ping_interval_ms=` | 30000 |
| `retry_async/retry_sync(delay=)` | `delay_ms=` | 2000 |
| `RateLimitError.retry_after` (seconds) | `RateLimitError.retry_after_ms` (the `Retry-After` header is in seconds and is converted) | `None` |
| constants `DEFAULT_TIMEOUT`, `DEFAULT_RETRY_DELAY`, `TOKEN_EXPIRY_SKEW_SECONDS`, `WS_*`, ... | same names with `_MS` and millisecond values | |

`RateLimitError.limit`/`remaining`/`reset` keep the server's values (`limit` is requests per second).
Token `expiresAt` stays epoch seconds, as the server sends it.

### Security
- Secrets no longer reach logs, reprs or exception text: `Config`, `Token`, `TokenRequest`,
  `OTPRequest`, `RefreshTokenRequest` and `OTPResponse` hide `api_secret`, `private_key`, tokens,
  OTP and `transaction_id` from `repr`; the REST client logs only method and path; the WebSocket
  client no longer logs the `Authorization` header, raw frames or URL query strings; a stray
  `print(request)` is gone; exception `response_body` is masked (`ssi_sdk.utils.redact`).
- `Auth(config, **kwargs)` / `Data(...)` etc. no longer mutate the caller's `Config` and raise
  `TypeError` on an unknown option instead of silently ignoring it.
- `Config.__repr__` masks `api_key` and drops the credentials from the `proxy` URL; the streaming parser no longer logs raw DATA frames.
- **Action for the owner:** a Bearer token used to be written to the log by the WebSocket client;
  revoke/rotate any token that was logged with an older version.

### Added
- IDE experience: full `Args`/`Returns`/`Raises` docstrings on every public method; explicit `Auth`/`AsyncAuth` token
  methods (no more `__getattr__`-only delegation); typed streaming callbacks (`on_market_flag`, `on_order`, ... as real
  typed properties) and `DataMessage`/`TradingMessage`; `PriceLike`, `NumberLike`, `StreamInterval`, `FCOStatusLike`,
  `FCOTypeLike`, `FCOOperatorLike` (enum or valid string); `BatchPlaceOrderItem`/`BatchCancelOrderItem` `TypedDict`s;
  enum members explained in class docstrings; `Attributes:` on response models; explicit `list_fco(...)` filters and
  `TradingWSService.client` / `close()`. `mypy` errors went from 107 to 55.
- `tests/integration`: a real-API suite covering every public method (sync and async from one test body), with three
  explicit safety levels (read-only / resting orders / orders that can fill). See `tests/integration/README.md`. (Superseded in 3.4.2: `tests/integration` and its README are not in this repository.)
- `API_METHODS.md` (generated list of every public method) and `tools/gen_api_methods.py`; `AGENT.md` rewritten as a
  full guide for developers and AI agents. (Superseded in 3.4.2: `tools/gen_api_methods.py` is not in this repository; `API_METHODS.md` is maintained by hand.)
- `OTPResponse` and `request_otp_typed()` (`transaction_id` exists only for Smart OTP).
- Exceptions: `SmartOTPPendingError`, `SmartOTPRejectedError`, `ReauthenticationRequired`,
  `DuplicateRequestError`; `RateLimitError` gained `status_code`, `retry_after_ms`, `limit`,
  `remaining`, `reset`; `APIError` accepts `headers`; all of them are exported from `ssi_sdk`. Enum `ServerErrorCode` covers every
  auth/OTP/refresh/signature/trading/data-validator code documented by the server (aliases for reused numbers);
  any refresh-token-unusable code (401101-401104, 401106-401108) now forces re-authentication.
- `Config`: `trading_api_domain` (URL of the trading REST API: `/api/v3/trading/*` and
  `/api/v3/account/*`; default `https://api.ssi.com.vn`, which follows `api_url`; `trading_api_url` property; the REST client shares the token and
  rate limiter), `trading_ws_domain` (order-entry WebSocket URL, default `wss://api.ssi.com.vn/ws/v3/trading`; `trading_ws_url` property builds `wss://<domain>/ws/v3/trading`), `device_id`, `user_agent`, `auto_reconnect`, `otp_poll_interval`, `otp_poll_max_wait`.
- Market data: `iter_ohlc()` / `get_ohlc_all()`; `securitiesSummary` and `masterdata` follow
  `pagesCount`; foreign-trade fields on `MarketIndexSummary`; `stock_type` on `SecuritiesInfo`;
  optional `ceiling`/`floor`/`ref_price` on `SecuritiesSummary`; `ALLOWED_TIMEFRAMES`.
- Trading: `place_batch_orders()` / `cancel_batch_orders()` (`POST`/`DELETE /order/batch`, <= `Config.max_batch_orders` orders (server default 20) (Superseded in 3.4.2: 20 is the SDK's own default; the server's `MaxBatchOrderCount` has a code default of 50 and the production value is not confirmed; see 3.4.2 Documentation), signed over the whole body,
  `BatchOrderRequest`/`BatchOrderResponse`/`BatchOrderResult`); trading WebSocket `subscribe_order_events()`; `sign()` uses RSA
  blinding and verifies its result; one shared FCO field parser for REST and stream models; optional `client_request_id` (idempotency key) on every `place_*` method;
  `get_fco_status_history()`; `OrderStatus` lists every status the servers emit.
- Streaming usability: `unsubscribe_order_status()` / `unsubscribe_portfolio()` / `unsubscribe_all()`; typed callbacks
  `on_market_flag`, `on_order`, `on_order_match`, `on_portfolio` (alongside `on_data`/`on_trading`, which still receive
  everything); `is_connected`, `reconnect_count`, `last_error` and `on_connection` (`ConnectionEvent`: connected /
  reconnected / disconnected / failed); clearer aliases `subscribe_orders`, `subscribe_index_ticks`,
  `subscribe_master_data`, `subscribe_session_flag`; README section 6.0 maps every topic to its method, message and callback.
- Streaming: `list_subscription()`, `subscribe_market()`, `subscribe_index_trade()`,
  `subscribe_index_summary()`, `OrderMatchMessage`, `MarketDataMessage`, position fields on
  `PortfolioMessage`, `avg_price`/`reject_reason`/`error_code`/... on `OrderStatusMessage`,
  open/high/low/average on `TradeMessage`, `ssi_sdk.utils.topic` (validated topic builder).
- Helpers in `ssi_sdk.utils`: `pick`, `is_no_content`, `to_opt_int`, `to_opt_float`, `to_decimal`,
  `to_enum`, `to_price_decimal`, `format_price`, `parse_date`, `require_symbol`,
  `require_date_range`, `require_exactly_one`, `ssi_sdk.utils.redact` (module) and `ssi_sdk.utils.topic` (module).
- Trading WebSocket (then in `ssi_sdk.experimental`, now `ssi_sdk`; see Unreleased: `trading_ws`, `async_trading_ws`, `TradingWSClient`,
  `AsyncTradingWSClient`, `TradingWSError`): signed order/FCO commands over `Config.trading_ws_url`.
  Not used by `Trading`/`Stream`.
  Aligned with the public Trading WS documentation: the only config is `Config.trading_ws_domain`
  (everything else is the shared `Config`); optional client keywords `signature_encoding`
  (`"base64"` per the documentation, `"hex"` as REST uses; a 401013 error message hints at the
  switch), `handshake_grace` (the refusal frame `{"code","msg"}` sent after HTTP 101 now raises
  `TradingWSError` from `connect()` / the pending request), `respect_rate_limit` /
  `max_rate_limit_wait` (waits for `resetMs` when `remaining == 0`) and `ping_interval`.
  `subscribe_order_events(account_no)` now needs one explicit account; added
  `subscribe_portfolio_events`, `unsubscribe_portfolio_events`, `unsubscribe_all_events`;
  `query_position` sends a boolean `querySummary` (and no empty `clientId`), `query_max_buy_sell`
  a numeric `price`, `fco_status_history` the key `fcoId`, `query_order_book` optional
  `symbol`/`order_status`/`page_index`/`page_size`; `list_fco` takes a single `process_status`.
- Optional OTP `code` for conditional orders: every `place_fco_*`, `cancel_fco`, the FCO params
  classes, `FCOCancelRequest` and the Trading WS `cancel_fco`.
- Streaming: `IndexSummaryMessage` + `on_index_summary` for `indexsummary.<code>` (payload kept raw: the
  public docs list no fields); topic codes are upper-cased (`vn30` -> `VN30`; accounts untouched).
  `FCOOrder` now uses the shared `parse_fco_common` like `FCOInfo` and the stream FCO message.
- `Config`: `api_url`, `streaming_url`, `trading_api_domain` and `trading_ws_domain` fall back to their defaults
  (`ssi_sdk.constant`) when not passed, `None` or blank (before, a blank `trading_ws_domain` built `wss:///...`).
- Tests: the integration suite prints every response/streamed message live (`SSI_IT_PRINT`, `SSI_IT_PRINT_LIMIT`).
- Tests: no OTP in config files; with no usable token the suites ask how to log in (type OTP / approve on the device /
  data only) via `tests/otp_login.py`; `SSI_OTP` (environment) skips the prompt; the legacy manual scripts are no longer collected
  by a plain `pytest`. (Superseded in 3.4.2: the integration suite, `tests/otp_login.py` and the manual scripts are not in the current `tests/` folder, which holds flat `unittest` files only.)
- **Breaking:** `Config.device_id` is removed. The `deviceId` of every order/FCO is this machine's id, read from the OS
  (`ssi_sdk.utils.get_device_id()`: the raw, unhashed machine id: macOS `IOPlatformUUID`, Linux machine-id, Windows
  `MachineGuid`, else the MAC address / host name; stable per machine); passing
  `device_id=` to `Config` or a client now raises `TypeError`. A missing device id can no longer fail an order.
- The REST client follows the server's rate-limit headers: `X-RateLimit-Limit` caps the request rate (never above
  `Config.rate_limit_per_second`; 0 stays unlimited), `X-RateLimit-Remaining: 0` rests one second, and a `429` on a `GET` is
  waited out (`Retry-After`, else 1s doubling; at most 3 retries, never a wait over 30s) before `RateLimitError` is raised.
  Orders/`POST`/`PUT`/`DELETE` are never replayed. The last numbers are on `rest_client.rate_limit`.
- `Config.max_batch_orders` (default **20**, the server's default; it was hard-coded to 50) (Superseded in 3.4.2: 20 is the SDK's own default, not the server's; the server code default is 50 and production is not confirmed): the largest batch for
  `place_batch_orders` / `cancel_batch_orders` (REST and Trading WS).
- Streaming: clearer aliases for the classic topics too (same methods, both services): `subscribe_trades`/`quotes`/`foreign_room`/
  `put_through`/`odd_lot`/`candles`/`exchange_trades`/`index_constituents`/`positions` and their `unsubscribe_…`.
- Fixed (first real Trading WS run): the async client was refused with HTTP 403 by the gateway (the default `websockets`
  User-Agent); both clients now send a browser-like `User-Agent` (`Config.user_agent` wins). The base64 signature was refused
  (401006), so `signature_encoding` defaults to `"auto"`: base64 first, and a refused signature (command not executed) is re-sent
  once as hex and remembered; refused both ways raises one clear error. (Superseded in 3.4.2: `"auto"` signs as hex from the start and a
  refused signature is never re-sent; see 3.4.2 Changed.)
- Fixed (real stream): the server sends `market.FLAG` (tail upper-cased), which was not recognised as the session flag and
  came out as an empty `MarketStatusMessage`. Topic types are now matched without regard to case. The flag's board code is
  the server's own (`HOSE`/`HNX`/`UPCOM`/`DER`).
- Streaming: `trade.index.<code>` ticks are now `IndexTickMessage` (the server's `IndexData`: value, change, advances/declines,
  ceilings/floors, totals), not a symbol `TradeMessage`; `Order.from_dict` also reads the order history's `instrumentId`/`buySell`.
  A test checks that the SDK reads every key of the server DTOs listed in `SERVER_MODELS_REFERENCE.md`.
- Fixed (found by the first real-API run): `/data/ohlc` answers 400213 "Invalid Date/Timestamp Format" to a bare `YYYY/MM/DD`;
  OHLC methods now complete a date-only `from`/`to` to `00:00:00` / `23:59:59`. The integration suite defaults to
  `rate_limit_per_second=3` (the server answered 429 to bursts).
- `parse_date` also reads `DD/MM/YYYY HH:MM:SS` (FCO status history times).
- Streaming connections are supervised: reconnect with capped exponential backoff and jitter, a
  fresh token on every connect, a proactive reconnect before the token expires, honouring the
  server's `{"code","msg"}` refusal frames (401/403: refresh once; 429: wait >= 30s), automatic
  resubscribe, and the old socket always closed before a new one opens.

### Changed
- The made-up placeholder MAC `A1:B2:C3:D4:E5:F6` is gone: every order/FCO sends this machine's real id
  (see the `device_id` entry under Added).
- **BREAKING** Only `GET` is retried on timeout. `POST`/`PUT`/`DELETE` (auth, OTP, orders, FCO)
  are sent exactly once.
- **BREAKING** `APIError.code` is the server's error code when the body has one (the HTTP status
  stays in `status_code`; the old string-of-status is the fallback). HTTP 200 carrying `code`
  other than 200/204 now raises `APIError`; the empty-result marker `{"code": 204}` yields empty
  results instead of parse errors.
- **BREAKING** `ensure_authenticated` treats a token with unknown expiry (`expires_at <= 0`) as
  expired, expires tokens 30s early, and raises `ReauthenticationRequired` when the session cannot
  be refreshed (401101/401103 clear the stored token). Concurrent refreshes make one server call.
- **BREAKING** `Account.account_type` is `None` when the server omits it (no default `Cash`) and
  the raw string for an unknown type.
- **BREAKING** `require_non_empty` treats `0`/`False` as present (it still rejects `None`, blank
  strings and empty collections).
- **BREAKING** Streaming `on_response` callbacks receive acks and no longer replace the
  `on_data`/`on_trading`/`on_heartbeat` handler; interval topics accept only `tick`/`1m`/`5m`;
  topics are validated before sending; `OrderStatusMessage.price` is a `Decimal` (or a string for
  ATO/ATC/MP) and `modify_time` is now `modified_time`.
- **BREAKING** `Order.os_quantity` is `None` (the server never sends it); `filled_quantity` and
  `cancel_quantity` read the server's `filledQty`/`cancelQty`.
- FCO: when placing, dates must be `YYYY/MM/DD HH:MM:SS` with `from <= to` and a window of at most 31 days (the contract says so, the server does not check);
  `fco/cancel` sends `deviceId`; `FCOParams.to_dict()` keeps a legitimate `0`; operators given as
  `0..4` in responses are parsed; response models tolerate unknown enum values.
- Prices are sent as plain decimal strings (no exponent notation); `quantity` must be a positive
  integer; `price=None` on a limit order is rejected instead of being sent as `"None"`. Market-priced
  helpers (ATO/ATC/MTL) keep sending `"0"`.
- `maxBuySell` reads `purchasingPower`; derivative responses no longer invent `0` for fields the
  server leaves out. Balance reads `advancedCashT0/T1`, `withdrawableSSI/VSDC`; PPMMR accepts the
  server's key casing; positions send `querySummary` explicitly and parse the derivative object.
- Numeric parsing accepts `"1234.0"`, `"2,493,089"` and rejects inf/nan; `to_price("ATO")` returns
  `OrderType.ATO` instead of `0`.
- Streaming heartbeat parsing no longer raises on the `PING_PONG` ack.

### Deprecated
- `MaxBuySellResponse.purchase_power` -> `purchasing_power`;
  `DerivativeAccountBalance.cash_withdrawable_ssi/_vsdc` -> `withdrawable_ssi/_vsdc`;
  `OrderStatusMessage.modify_time` -> `modified_time`;
  `PortfolioMessage.total_asset/cash_balance/stock_value` (the server never sends them).
- `get_ohlc_1week_historical` / `get_ohlc_1month_historical` now raise `ValidationError`: the
  server rejects those timeframes (400210).

### Fixed
- `EquityPosition` now carries `t1_buy_quantity` / `t2_buy_quantity` (the server's `t1BuyQuantity` / `t2BuyQuantity`,
  added to REST and trading-WS `position` next to `t1SellQuantity` / `t2SellQuantity`); they were silently dropped.
- `subscribe_board`/`subscribe_index` (and their `unsubscribe_*`) now send `trade.<code>@*`, `quote.<code>@*` and
  `room.<code>@*`. By the server's routing (`ConnectionManager.IsBasketIndexPattern`/`IsExchangePattern`) a basket
  index or exchange is only fanned out to its symbols with the `@*` interval; the bare `trade.VN30`/`trade.HOSE`
  was acked "ok" but never matched a tick. The topic builder accepts `@*` (`STREAM_INTERVAL_ALL`) for `trade`/`quote`/
  `room`/`put`/`oddlot` with one concrete code. Based on reading the server code (its public docs still show the bare
  form); not yet confirmed against a live server.
- A comma list in one topic (`VNM,FPT`) is rejected with `ValidationError`: the server never splits on commas, so it
  was acked "ok" and matched nothing. Pass a list of filters instead (one topic each).
- FCO price words (`ATO`/`ATC`/`MTL`/`MP`/`MOK`/`MAK`, any case, string or `OrderType`) always send `slip` 0; `LO`/`PLO` and numbers keep it.
- Server quirks the SDK now shields callers from: minute/hour OHLC with a ``to`` after today (the server then returns
  nothing) is cut to the end of today; ``page``/``size`` < 1 are refused locally (the server validates neither);
  subscribe/unsubscribe requests (and the resubscribe after a reconnect) are split into frames under the server's
  4096-byte ``MaxMessageSize`` (a 600-symbol subscribe was ~9.6 KB in one frame). (Superseded in 3.4.2: the claim about a server 4096-byte limit is no longer made; splitting a subscribe below 4000 bytes is the SDK's own precaution. See the 3.4.2 Documentation section.)
- `place_fco_stop`/`place_fco_stop_limit` accept the operator as a string (``"greater_or_equal"``) as the type hint
  promises; anything else raises `ValidationError`.
- The sync `ping(interval=...)` loop kept running after `disconnect()` and raised `WebSocketError` inside its
  background thread; `disconnect()` now stops the ping loop (sync and async) and the loop ends quietly when the
  connection is gone. (Found by the new integration suite.)
- `sign()` raised raw XML/base64 errors for a missing or malformed `private_key`; it now raises `ValidationError`
  (fail closed, no key material in the message).
- FCO and trading-WebSocket params accept `Decimal` numbers (they raised `TypeError` in `json.dumps`).
- `FCOOrderUpdateMessage` no longer raises on an unknown `processStatus`/`type`; FCO responses also read the
  the spec's casing (`price_operator`, `Username`, `IsPlaceOrder`, `matchedQuality`, `uniquedId`) as a fallback.
- A server refusal of a subscription (`Denied (account)`, `Denied (scope)`, `Invalid`) is logged as a warning
  (category only, never the topic/account); a failing user handler is logged with a masked message.
- `MarketIndexes.board_raw`; `DownloadData`/`DownloadDataRequest` documented as deprecated.
- `retry_*` raised `UnboundLocalError` for a negative `max_retries`.
- `_parse_token` marked malformed responses with HTTP 202, which made the Smart OTP poll loop
  treat them as "pending".
- A WebSocket frame that was not a JSON object crashed the receive loop.
- `GTDParams.from_dict` read `side` from the wrong key; `FCOCancelResponse.from_dict` was
  annotated as returning `FCOPlaceResponse`; `_build_fco_params` was a no-op.

### Not implemented (by design, pending decisions)
- Bulk OHLC download (`download_ohlc_*`: the server has no `data/file` endpoint yet). (Superseded in 3.4.2: the server does have `GET data/file` and `GET data/download`; the SDK now supports them through four download methods, `download_ohlc_by_date`, `download_ohlc_by_range`, `download_ohlc_by_year` and `download_ohlc_daily_history`; the old `download_ohlc_1minute` and `download_ohlc_1day` were removed. See 3.4.2 Added and Removed.)
- Batch order REST and `fcoEvent` streaming. (Superseded in 3.4.2: this line was already out of date. Batch order REST (`place_batch_orders` / `cancel_batch_orders`) exists since 3.3.0 (see the 3.3.0 notes) and 3.4.2 adds the Trading WebSocket batch methods; `StreamingType.FCO_ORDER` (`"fcoEvent"`, import from `ssi_sdk.enums`) exists. See 3.4.2 Added.)
