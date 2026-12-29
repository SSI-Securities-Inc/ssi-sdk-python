# AGENT.md - Integration Guide for AI Coding Assistants: ssi-sdk (Python) 3.4.3

This guide is for AI coding assistants and for people who write code against the Python package `ssi-sdk` 3.4.3 (import name `ssi_sdk`). It is meant to be complete enough that you never have to guess a name, a default or a behaviour. Every name in backticks exists in the SDK source (folder `ssi_sdk/`), except standard Python, `httpx` and HTTP names (for example `asyncio`, `Decimal`, `httpx.TimeoutException`, `AttributeError`), which are marked as standard where it matters.

Source of truth: the code in folder `ssi_sdk/`. If this guide and the code ever disagree, the code wins. Statements about the server come from the SDK code, its docstrings and `CHANGELOG.md`; nothing here was checked against the live server.

Companion files:

| File | What it is |
|------|------------|
| `API_METHODS.md` | List of every public method (signature + one line). Maintained by hand; the generator `tools/gen_api_methods.py` is not in this repository, so check a changed signature against the code |
| `README.md` | Narrative usage guide (Vietnamese): auth, data, trading, streaming, errors, migration |
| `CHANGELOG.md` | What changed, which changes are breaking, what is deprecated, known limitations |

Contents:
1. Installation, version, runtime
2. Configuration
3. Authentication
4. Public API reference (every public method, sync and async)
5. Models and fields
6. Enums, constants, error codes
7. Streaming and Trading WebSocket behaviour
8. Safety rules for generated integration code
9. Code examples
10. Upgrading from 3.3.2, and known limitations

Appendix A: working on the SDK itself (repository rules, CRLF)

---

## 1. Installation, version, runtime

```bash
pip install "ssi-sdk==3.4.3"        # from the package index your organisation uses (PIP_INDEX_URL)
```

| Item | Value |
|------|-------|
| Distribution name | `ssi-sdk` |
| Import name | `ssi_sdk` (enums in `ssi_sdk.enums`, models in `ssi_sdk.models`) |
| Version | 3.4.3 (`ssi_sdk.__version__` = `"3.4.3"`, from `ssi_sdk/_version.py`; `pyproject.toml` reads it, `dynamic = ["version"]`) |
| Python | `>= 3.10` (`requires-python = ">=3.10"`) |
| Runtime dependencies | `httpx>=0.27.0`, `websockets>=13.0` (async WebSocket), `websocket-client>=1.7.0` (sync WebSocket). Nothing else |
| API | SSI FastConnect v3: REST (auth, market data, account, portfolio, orders, conditional orders) and two WebSockets (market data + trading events stream; trading WebSocket for orders) |
| Sync and async | every client and service exists twice with the **same method names and arguments**: `Auth`/`AsyncAuth`, `Data`/`AsyncData`, `Trading`/`AsyncTrading`, `Stream`/`AsyncStream`, `trading_ws`/`async_trading_ws`. Async methods are coroutines (`await`); `iter_ohlc` of the async service is an async generator (`async for`) |
| Durations | always milliseconds with an `_ms` suffix (`timeout_ms`, `retry_delay_ms`, `retry_after_ms`, `timeout_ms=` arguments, `ping_interval_ms` ...) |
| Prices | input type `PriceLike` = `Decimal | int | float | str`; sent as a plain decimal string (no exponent). Pass `Decimal` or `str` for exact prices. Response models mostly use `float`/`int` (see section 5 for `Decimal` and `*_raw` fields) |
| Quantities | positive `int` |
| Dates | strings: `"YYYY/MM/DD"`, and `"YYYY/MM/DD HH:MM:SS"` where a time is required (FCO validity window) |

Top-level imports (`from ssi_sdk import ...`): `Auth`, `AsyncAuth`, `Data`, `AsyncData`, `Trading`, `AsyncTrading`, `Stream`, `AsyncStream`, `trading_ws`, `async_trading_ws`, `TradingWSService`, `AsyncTradingWSService`, `TradingWSClient`, `AsyncTradingWSClient`, `TradingWSResponse`, `TradingEvent`, `TradingEventKind`, `SubscribeAckResult`, `RejectedCategory`, `CloseInfo`, `Config`, and the exceptions `SSIError`, `AuthenticationError`, `ForbiddenError`, `ReauthenticationRequired`, `SmartOTPPendingError`, `SmartOTPRejectedError`, `APIError`, `DuplicateRequestError`, `RateLimitError`, `ValidationError`, `WebSocketError`, `TradingWSError`, plus `__version__`.

Enums: `from ssi_sdk.enums import OrderSide, OrderType, OrderStatus, Board, Timeframe, FCOType, FCOOperator, FCOStatus, AccountType, ServerErrorCode, HTTPStatus, ...` (section 6). Models: `from ssi_sdk.models import Token, PlaceOrderResponse, ...` (section 5).

Layout (dependencies point one way, top to bottom):

```
Facade clients   Auth / Data / Trading / Stream (+ Async* twins), trading_ws()    ssi_sdk/client.py
   +-- Services  token_manager, market_data, account, portfolio, trading, streaming, trading_ws   ssi_sdk/services/
        +-- Transport   rest_client (httpx), websocket_client, dispatch, reconnect, trading_ws, get_retry, close_info
             +-- Leaves  models/, enums/, utils/, constant.py, config.py, exceptions.py
```

---

## 2. Configuration

### 2.1 `Config` (`from ssi_sdk import Config`)

`Config` is a stdlib `@dataclass`. Every field is optional (has a default). Build it once and pass it to `Auth(config)` / `AsyncAuth(config)`; `Auth(config, **overrides)` builds a copy with `dataclasses.replace` (your `Config` is never mutated) and raises `TypeError` for an unknown option name; `Auth(**options)` without a config builds `Config(**options)`.

| Field | Type | Default | Meaning and limits |
|-------|------|---------|--------------------|
| `client_id` | `str` | `""` | your FastConnect client id; sent in balance / position requests and used by the trading WebSocket service |
| `api_key` | `str` | `""` | consumer key (masked in `repr`) |
| `api_secret` | `str` | `""` | consumer secret (left out of `repr`) |
| `private_key` | `str` | `""` | base64 of the XML RSA private key; signs orders, FCO and batch commands (left out of `repr`). Missing or malformed key raises `ValidationError` before anything is sent |
| `api_url` | `str` | `"https://api.ssi.com.vn"` | REST base for auth and market data |
| `streaming_url` | `str` | `"wss://stream.ssi.com.vn/ws/v3"` | market data + trading events stream (must be `wss://`) |
| `trading_api_domain` | `str` | `"https://api.ssi.com.vn"` | host of `/api/v3/trading/*` and `/api/v3/account/*`. While it is the default, `Config.trading_api_url` follows `api_url`. A bare `host[:port]` gets `https://`; a scheme other than http/https raises `ValidationError` |
| `trading_ws_domain` | `str` | `"wss://api.ssi.com.vn/ws/v3/trading"` | trading WebSocket; `Config.trading_ws_url` adds `wss://` and the path `/ws/v3/trading` when missing |
| `timeout_ms` | `int` | `60000` | HTTP timeout per request (ms). Also the default `request_timeout_ms` of `trading_ws(...)` |
| `max_retries` | `int` | `5` | timeout retries (a `GET` is also capped by `max_get_retries`; non-GET requests are never retried by default) |
| `retry_delay_ms` | `int` | `2000` | base of the timeout backoff (doubling, at most 5 s per GET retry) |
| `max_get_retries` | `int` | `3` | retries of a REST `GET` after the first call on HTTP 502/503/504, connection errors and timeouts. Range `0..10`; `None` means 3; `0` turns off the retry on 502/503/504, connection errors and timeouts; a GET that gets HTTP 429 is still waited for and replayed up to 3 times (`RATE_LIMIT_MAX_RETRIES`), whatever `max_get_retries` is. Not an `int` (also `bool`, `float`, `str`), negative or `> 10` raises `ValidationError` when the `Config` is built **or** when the field is assigned. Total extra waiting per GET is capped at 15 s, each wait at 5 s (`Retry-After` honoured up to 10 s). On by default since 3.4.2 |
| `rate_limit_per_second` | `int` | `10` | client-side throttle for REST (0 = off); it also slows down when the server's `X-RateLimit-Limit` is lower |
| `max_batch_orders` | `int` | `20` | most orders per batch the SDK accepts (REST and trading WebSocket). 20 is the SDK's own default; the server's `MaxBatchOrderCount` has a code default of 50 and is set per environment (production value not confirmed). A value that is not an `int >= 1` is silently reset to 20 at construction |
| `accept_language` | `str | None` | `None` | optional `Accept-Language` header on REST only (not on WebSockets). One tag of letters, digits and `-`, at most 35 characters (`"vi"`, `"en"`, `"en-US"`). Anything else raises `ValidationError` at construction or assignment; `None`/`""` sends no header |
| `auto_reconnect` | `bool` | `True` | the stream client re-opens a dropped socket and re-sends subscriptions. Does not apply to the trading WebSocket (it never reconnects by itself) |
| `otp_poll_interval_ms` | `int` | `5000` | Smart OTP approval polling interval |
| `otp_poll_max_wait_ms` | `int` | `60000` | Smart OTP total polling time (max polls = this / interval) |
| `user_agent` | `str | None` | `None` | `User-Agent` of HTTP requests, order payloads and the trading WebSocket upgrade. `None` keeps a browser-like default (the gateway firewall refuses bare library agents) |
| `proxy` | `str | None` | `None` | HTTP proxy URL (shown without credentials in `repr`) |
| `log_level` | `str` | `"INFO"` | level of the `ssi_sdk` logger. `"DEBUG"` also prints one line per REST request and one per response, with secrets masked (see 2.4); do not enable it in production |
| `download_hosts` | `tuple[str, ...]` (a `list` or `tuple` is accepted) | `()` | hosts besides the `api_url` host that an OHLC file download link may point at (see 4.1a); needed only when the file server is on another host. Each entry is `host` or `host:port`, ASCII, no scheme, path or user info, at most 16; an IP literal is accepted only when listed. The access token is sent to these hosts. A bad value raises `ValidationError` at once, without echoing it |

Properties: `Config.trading_api_url` (str), `Config.trading_ws_url` (str). `repr(config)` hides `api_secret` and `private_key` and masks `api_key`.

There is **no** `device_id` option: every order/FCO carries this machine's own id (`ssi_sdk.utils.get_device_id()`), and a missing id raises `ValidationError` before any request. Endpoints left empty, `None` or blank fall back to their defaults. Only `wss://` WebSocket URLs are accepted (`WebSocketError` otherwise).

Read secrets from the environment (or a vault) and fail fast when they are missing; never put real values in code, tests or defaults:

```python
import os
from ssi_sdk import Config

def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"missing environment variable {name}")   # name only, never the value
    return value

config = Config(
    api_key=require_env("SSI_API_KEY"),
    api_secret=require_env("SSI_API_SECRET"),
    private_key=require_env("SSI_PRIVATE_KEY"),      # needed only for orders / FCO
    client_id=os.environ.get("SSI_CLIENT_ID", ""),
)
```

### 2.2 REST retry and rate limits

- Only `GET` is retried (502/503/504, connection errors, timeouts; up to `max_get_retries` + 1 calls). `POST`/`PUT`/`DELETE`/`PATCH` (orders, cancels, FCO, batch, auth, OTP) are **never** retried. A `GET` that gets HTTP 429 is waited for (`Retry-After`, else 1 s doubling) and replayed up to 3 times, whatever `max_get_retries` is; a wait longer than 30 s (`RATE_LIMIT_MAX_WAIT_MS`) is not taken: `RateLimitError` is raised at once. After the third replay `RateLimitError` is raised. Other verbs raise `RateLimitError` at once.
- `RateLimitError.retry_after_ms` (ms, `None` if the server sent nothing usable), `.limit`, `.remaining` come from the response headers; the server sends no reset time.

### 2.3 Trading WebSocket options (keyword arguments of `trading_ws(auth, **options)` / `await async_trading_ws(auth, **options)`)

The URL comes from `Config.trading_ws_url`; everything else is an optional keyword argument (passed to `TradingWSClient` / `AsyncTradingWSClient`):

| Option | Default | Meaning |
|--------|---------|---------|
| `signature_encoding` | `"auto"` | `"auto"` and `"hex"` sign as **hex** (what the server verifies, same as REST). `"base64"` signs as base64 and is used **only** when you set it explicitly. No mode ever re-sends a refused command |
| `request_timeout_ms` | `Config.timeout_ms` (60000) when created through `trading_ws`; `10000` on the bare client | wait for the first response frame of a command; a timeout raises `WebSocketError` and the command is **not** retried |
| `handshake_grace_ms` | `500` | after HTTP 101, wait this long for a refusal frame `{"code": 401|403|429|500, "msg"}`; `0` skips |
| `respect_rate_limit` | `True` | after a response whose rate limit says `remaining == 0`, wait for its `resetMs` before the next command |
| `max_rate_limit_wait_ms` | `2000` | upper bound of that wait |
| `ping_interval_ms` | `30000` | send `ping_pong` this often to notice a hung connection; `None` disables |
| `user_agent` | `Config.user_agent` or the SDK's browser-like default | `User-Agent` of the upgrade request |

`connect_fn`, `clock`, `sleep_fn` exist for tests only.

---

### 2.4 DEBUG log of REST calls

- Turn it on with `Config(log_level="DEBUG")`. At any other level (the default is `"INFO"`) nothing extra is printed and no masking work is done. The lines go to the `ssi_sdk` logger (to stdout with the default setup).
- **Warning:** DEBUG logs contain business data such as order contents and balances even though secrets are masked; do not enable DEBUG in production, and treat DEBUG logs as sensitive.
- Each REST call writes one request line and one response line. Fields: method, path (no query), `query` (masked), `headers`, `body` (masked), `status`, `ms` (elapsed time) and `size` (bytes). Headers: a value is shown only for an allowlist (`Accept`, `Accept-Encoding`, `Accept-Language`, `Cache-Control`, `Content-Encoding`, `Content-Length`, `Content-Type`, `Date`, `Retry-After`, `User-Agent`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and the id headers `Request-Id`, `X-Request-Id`, `X-Correlation-Id`, `Trace-Id`, `X-Trace-Id`, `traceparent`, `X-Amzn-RequestId`, `X-Amzn-Trace-Id`); any other header shows its name and `[redacted]`; `Authorization` shows `Bearer [redacted]`. A request or trace id is not a field of its own: it shows only inside `headers`, when the server sends one of the id headers above. `body` is `-` when empty, `[binary N bytes]` for a binary body, `[stream]` for a streamed one. A call that gets no answer writes `<-- METHOD path error=<ExceptionType> ms=<n>` instead. Example (made-up values; headers shortened):

```
--> POST /api/v3/trading/order query=- headers={"Accept":"application/json","Authorization":"Bearer [redacted]","Content-Type":"application/json"} body={"accountNo":"***789","symbol":"VNM","price":25500,"volume":100,"code":"[redacted]"} size=86
<-- POST /api/v3/trading/order status=200 ms=41 size=87 headers={"Content-Length":"87","Content-Type":"application/json","X-Request-Id":"req-0001"} body={"orderId":"1234","accountNo":"***789","price":25500,"volume":100,"symbol":"VNM"}
```

- OHLC download (4.1a) makes several requests and prints each one. The tags: `[seg i/N]` = listing request `i` of `N` (a 1m range needs several), `[file k/M]` = file `k` of the `M` files of that listing request that the SDK handles (a file an earlier listing request already returned is dropped, so `M` can be lower than the number of `dataLink` in the listing response), `try=k` = the `k`-th try (shown from 2, and it also counts the request for a new link). The listing step (`GET data/file`) prints the full masked lines; `dataLink` is hidden entirely. The download step (`GET data/download`) prints metadata only: no file content, no link, no file name:

```
<-- [seg 1/2] GET /api/v3/data/file status=200 ms=120 size=1480 headers={...} body={"files":[{"dataLink":"[redacted]",...}]}
--> [seg 1/2][file 3/5] GET /api/v3/data/download
<-- [seg 1/2][file 3/5] GET /api/v3/data/download status=200 ms=1840 size=5242880
```

- Masking rules (summary; code: `ssi_sdk/utils/http_log.py`):
  - Hidden whole as `[redacted]`: passwords, API keys and secrets, tokens, OTP / PIN, signatures, session and cookie values, customer identity numbers, `clientId`, `deviceId`, `username`, `dataLink`, `transactionId`, `accountName`. A key is matched by name part, ignoring case, `_` and `-`, so a short part can hide a harmless key.
  - Account numbers keep their last 3 characters (`***789`); 3 characters or fewer are hidden whole.
  - The body of a `/api/v3/auth/` call (token, refresh, OTP request), request and response, is never shown: `[redacted: auth body]`.
  - `code` is hidden only in the request body of `/api/v3/trading/` calls (orders, FCO), where it is an OTP; elsewhere it is a server error code and stays visible.
  - Business data (prices, volumes, symbols, balances, order ids) is NOT masked.
  - If masking fails, the field shows `[redacted: unable to log body]` (or `headers`, `query`): fail closed. This also happens for JSON nested deeper than 64 levels, for a field that takes more than 250 ms to mask, and for malformed JSON that contains a sensitive word or a backslash.
  - Size: the masked text is cut at 4096 bytes and ends with `[truncated N bytes]`. A body above 4 MiB is not read (`[body skipped: N bytes]`). A body above 64 KiB is not masked whole: a prefix (16 KiB, then 128 KiB if more text is needed) is masked and cut; a secret that starts inside the prefix and ends outside it is hidden up to the end of the prefix.
- Known limits (the masking is by pattern, so it can miss a secret that has no keyword next to it):
  - a bare account number or token in free text outside the forms the masking recognises;
  - JSON nested in many levels of string escaping (5 to 6 levels or more) and doubly escaped text;
  - malformed JSON syntax in a query, a path or a header;
  - `Basic <credentials>` outside the `Authorization` header;
  - a keyword glued to other letters with no separator;
  - a keyword with a separator inside, such as `pass_word=VALUE` or `pass-word=VALUE`, in free text or in a string value (as a JSON key `pass_word` is hidden);
  - it can hide too much: plain prose such as `Bearer bonds` is masked;
  - `N` in `[truncated N bytes]` is only approximate for a large indented body.
- The DEBUG records of `httpx` and `httpcore` (only if you turn those loggers on yourself) are filtered too: `token=...`, the account and identity values of a URL query, and the headers `Authorization`, cookies, `X-Signature` and any header whose name contains key, token, secret, signature or session (also link, location, credential) are hidden.

## 3. Authentication

### 3.1 Flow

```python
from ssi_sdk import Auth, Data, Trading, Stream

with Auth(config) as auth:                       # closes HTTP resources on exit
    auth.ensure_authenticated(otp=user_otp)      # login, or reuse / refresh a live token
    data, trading, stream = Data(auth), Trading(auth), Stream(auth)   # all share this token
```

| Situation | Call |
|-----------|------|
| SMS / e-mail OTP, or the code shown in the Smart OTP app | `auth.ensure_authenticated(otp="...")` |
| Smart OTP push approval | `o = auth.request_otp_typed()` then `auth.ensure_authenticated(transaction_id=o.transaction_id)` (polls every `otp_poll_interval_ms` up to `otp_poll_max_wait_ms`; overrides `poll_interval_ms=`, `poll_max_retries=`) |
| Token kept from elsewhere | `auth.set_token(Token(...))` then `auth.ensure_authenticated()` |
| Market data only | `auth.authenticate()` without OTP (a token without trading rights; do not mix with an OTP session of the same `api_key`) |

`Auth` / `AsyncAuth` members (async: same names, `await`, `async with`):

| Member | Signature / type | Notes |
|--------|------------------|-------|
| constructor | `Auth(config: Config | None = None, **kwargs)` | see 2.1 |
| `authenticate` | `(otp: str | None = None, transaction_id: str | None = None) -> Token` | always calls the server. Passing both raises `AuthenticationError` |
| `ensure_authenticated` | `(otp=None, transaction_id=None, poll_interval_ms: float | None = None, poll_max_retries: int | None = None) -> str` | returns the access token string: a still-valid token as is, else refresh if possible, else authenticate with the OTP / transaction id given |
| `refresh` | `() -> Token` | force a refresh with the refresh token |
| `request_otp` | `() -> dict` | ask the server to send an OTP or push an approval |
| `request_otp_typed` | `() -> OTPResponse` | same, typed (`message`, `transaction_id`) |
| `set_token` | `(token: Token) -> None` | install a token you stored |
| `token` | property `Token | None` | |
| `access_token` | property `str | None` | never log it |
| `is_token_expired` | property `bool` | missing or (nearly) expired |
| `has_refresh_token`, `can_refresh` | properties `bool` | |
| `config`, `rest_client` | properties | shared by `Data`/`Trading`/`Stream` |
| `close` | `() -> None` | also called by the context manager |
| `token_manager` | attribute | the underlying `TokenManager` / `AsyncTokenManager` |

### 3.2 Rules the code enforces

- A token counts as expired 30 s before `expires_at` (`TOKEN_EXPIRY_SKEW_MS`); an unknown expiry counts as expired. `expires_at` is **epoch seconds**.
- Refresh is single-flight per process (a lock); concurrent callers share one refresh.
- One active session per `api_key`: a login or refresh anywhere invalidates other holders of that key. Reusing an old refresh token revokes the session; refresh errors 401101, 401102, 401103, 401104, 401106, 401107, 401108 (`REFRESH_REAUTH_CODES`) raise `ReauthenticationRequired` (a new OTP is needed; do not retry).
- REST calls do **not** refresh the token by themselves: the bearer header is set by `authenticate` / `refresh` / `set_token` / `ensure_authenticated`. In a long-running process call `auth.ensure_authenticated()` before a unit of work (it is cheap while the token is valid). The streaming client and the trading WebSocket get their token from `ensure_authenticated` on every (re)connect.
- The bearer token is sent only in the `Authorization` header, never in a URL.

### 3.3 401 vs 403

| Case | Exception | What to do |
|------|-----------|------------|
| HTTP 401 (bad / expired token, bad credentials, wrong OTP) | `AuthenticationError` | call `ensure_authenticated()` (with a new OTP if it raises `ReauthenticationRequired`); then decide, never loop |
| HTTP 403 (valid token without the scope, code 403100) or a stream `{"code": 403}` refusal | `ForbiddenError` | not retryable; fix the token's rights / account (a stream refusal is raised only after the SDK has already reconnected once with a fresh token, see 7.2; do not retry it further) |
| Smart OTP not approved yet (HTTP 202 / 401114) | `SmartOTPPendingError` | call again with the same `transaction_id` |
| Smart OTP rejected, unknown or from another session (code 401115 / 401113 / 401116 in an HTTP 401 or 403 response; the same code in an HTTP 2xx body raises `APIError`) | `SmartOTPRejectedError` | start over with `request_otp_typed()` |
| Session cannot be refreshed | `ReauthenticationRequired` | ask the user for a new OTP |

`ForbiddenError`, `SmartOTPPendingError`, `SmartOTPRejectedError` and `ReauthenticationRequired` are all subclasses of `AuthenticationError`, so `except AuthenticationError` also catches them. Catch the specific classes **first** when you need to tell them apart.

---

## 4. Public API reference

Reach the services through the facades:

| Facade | Attribute | Service (sync / async) |
|--------|-----------|------------------------|
| `Data(auth)` / `AsyncData(auth)` | `.market_data` | `MarketDataService` / `AsyncMarketDataService` |
| `Trading(auth)` / `AsyncTrading(auth)` | `.trading` | `TradingService` / `AsyncTradingService` |
| | `.account` | `AccountService` / `AsyncAccountService` |
| | `.portfolio` | `PortfolioService` / `AsyncPortfolioService` |
| `Stream(auth)` / `AsyncStream(auth)` | `.streaming` | `StreamingService` / `AsyncStreamingService` |
| `trading_ws(auth, **options)` / `await async_trading_ws(auth, **options)` | (returns the service) | `TradingWSService` / `AsyncTradingWSService` |

All facades are context managers (`with` / `async with`). The tables below list the sync signature; the async service has the **same** name and arguments and returns the same type through `await` (checked by introspection: no method exists on only one side, no signature differs apart from the transport type in the constructor).

Common exceptions for every REST call: `ValidationError` (input refused locally, nothing sent), `AuthenticationError` / `ForbiddenError` (401 / 403), `RateLimitError` (429), `APIError` (any other HTTP error, or HTTP 200 with a `{code, msg}` body whose code is not 200/204), and the standard `httpx.TimeoutException` / `httpx.TransportError` when the network fails and no retry applies. Write calls can also raise `DuplicateRequestError` (HTTP 409).

### 4.1 Market data: `MarketDataService` (`data.market_data`)

Dates: `"YYYY/MM/DD"` (OHLC also accepts `"YYYY/MM/DD HH:MM:SS"`); `from <= to`, else `ValidationError`. `symbol` is one ticker (letters/digits). Paging: `page >= 1`, `size` default 1000 (`DEFAULT_SIZE`). An empty result (`{"code": 204}` or a bare HTTP 204) is an empty list or `None`. Since 3.4.2 a body whose `code` is not 200/204 raises `APIError` even when it carries rows.

| Method | Returns | Notes |
|--------|---------|-------|
| `get_ohlc_1minute(symbol)` | `list[OHLCData]` | bars of the latest trading day; same for `get_ohlc_3minute`, `get_ohlc_5minute`, `get_ohlc_15minute`, `get_ohlc_1hour` |
| `get_ohlc_1minute_historical(symbol, from_date, to_date, page=1, size=1000)` | `list[OHLCData]` | one page, **newest first**; same for `_3minute_`, `_5minute_`, `_15minute_`, `_1hour_`. For minute/hour bars a `to_date` after today is cut to the end of today |
| `get_ohlc_1day_historical(symbol, from_date, to_date, page=1, size=1000)` | `list[OHLCData]` | daily bars, one page |
| `get_ohlc_1week_historical(...)`, `get_ohlc_1month_historical(...)` | - | deprecated: always raise `ValidationError` (the server answers 400210). Use daily bars |
| `get_ohlc_all(symbol, timeframe, from_date=None, to_date=None, size=1000, ascending=False)` | `list[OHLCData]` | every page of a range; `timeframe` is a `Timeframe` in `ALLOWED_TIMEFRAMES` (1m, 3m, 5m, 15m, 1h, 1d; 1w/1M raise `ValidationError`); dates default to the start / end of today; `ascending=True` gives oldest first |
| `iter_ohlc(symbol, timeframe, from_date=None, to_date=None, size=1000)` | `Iterator[OHLCData]` (async: `AsyncIterator`, use `async for`) | lazy version of `get_ohlc_all`, newest first, fetches page after page |
| `download_ohlc_by_date(symbol, timeframe, date, dest_dir, *, overwrite=False, limits=None)` | `list[OHLCFile]` | Parquet file(s) of one day (1m or 15m), see 4.1a |
| `download_ohlc_by_range(symbol, timeframe, from_date, to_date, dest_dir, *, overwrite=False, limits=None)` | `list[OHLCFile]` | Parquet files of a date range (1m or 15m) |
| `download_ohlc_by_year(symbol, timeframe, year, dest_dir, *, overwrite=False, limits=None)` | `list[OHLCFile]` | Parquet files of a year (1m or 15m) |
| `download_ohlc_daily_history(symbol, dest_dir, *, overwrite=False, limits=None)` | `list[OHLCFile]` | whole 1d history, one file `<SYMBOL>.parquet` |
| `get_indexes()` | `list[MarketIndexes]` | all indexes |
| `get_indexes_by_board(board: Board)` | `list[MarketIndexes]` | |
| `get_index_summary(index)` | `MarketIndexSummary | None` | latest summary, e.g. `"VN30"` |
| `get_index_summary_historical(index, trading_date)` | `MarketIndexSummary | None` | `trading_date` must be a real `YYYY/MM/DD` date |
| `get_board_summary(board: Board)` | `MarketIndexSummary | None` | |
| `get_board_summary_historical(board: Board, trading_date)` | `MarketIndexSummary | None` | real `YYYY/MM/DD` date |
| `get_securities_info(symbol)` | `SecuritiesInfo | None` | one security |
| `get_securities_info_by_index(index)` | `list[SecuritiesInfo]` | |
| `get_securities_info_by_board(board: Board)` | `list[SecuritiesInfo]` | |
| `get_securities_summary(symbol)` | `list[SecuritiesSummary]` | today |
| `get_securities_summary_historical(symbol, from_date, to_date)` | `list[SecuritiesSummary]` | |
| `get_securities_summary_by_index(index)` | `list[SecuritiesSummary]` | today, all members |
| `get_securities_summary_by_index_historical(index, from_date, to_date)` | `list[SecuritiesSummary]` | |
| `get_master_data()` | `list[MasterData]` | today's ceiling / floor / reference price for all symbols |
| `get_master_data_historical(from_date, to_date)` | `list[MasterData]` | |
| `get_corporate_actions(symbol=None, language="vn")` | `list[CorporateAction]` | today; `language` in `("vn", "en")` |
| `get_corporate_actions_historical(from_date, to_date, symbol=None, language="vn")` | `list[CorporateAction]` | range of at most 5 days (`CORPORATE_ACTIONS_MAX_DAYS`) |

### 4.1a Downloading OHLC files (Parquet): `download_ohlc_*`

Same four methods on `MarketDataService` and `AsyncMarketDataService` (async: `await`). They write whole Parquet files to disk and return `list[OHLCFile]`; they are not the same as `get_ohlc_*` (which return `OHLCData` in memory). The SDK asks the server for the file links, then downloads each file; the caller only sees local files.

| Method | Signature (after `self`) |
|--------|--------------------------|
| `download_ohlc_by_date` | `(symbol, timeframe, date, dest_dir, *, overwrite=False, limits=None)` |
| `download_ohlc_by_range` | `(symbol, timeframe, from_date, to_date, dest_dir, *, overwrite=False, limits=None)` |
| `download_ohlc_by_year` | `(symbol, timeframe, year: int, dest_dir, *, overwrite=False, limits=None)` |
| `download_ohlc_daily_history` | `(symbol, dest_dir, *, overwrite=False, limits=None)` |

Input rules (all checked locally; a wrong value raises `ValidationError` and nothing is sent):
- `symbol`: 1-12 ASCII letters or digits (sent upper-case). `timeframe`: only `Timeframe.MINUTE_1` or `Timeframe.MINUTE_15`; `1d` is refused and has its own method (`download_ohlc_daily_history`, no `timeframe` argument).
- Dates: exactly `YYYY/MM/DD`, a real day. `date` / `to_date` must not be after today in UTC+7; `from_date <= to_date`. `year`: an `int` 1-9999 (not `bool` or `str`), not after the current year (UTC+7); the current year is cut at today.
- `dest_dir`: `str` or `os.PathLike`, created when missing; empty or whitespace-only is refused. `overwrite` must be a `bool`; `limits` a `DownloadLimits` or `None`. A 1m range that needs more than `max_requests` listing requests is refused before any request.

Behaviour the caller must know:
- Files come back whole, as the server serves them: 1m files are weekly, 15m monthly, 1d is the whole history (one file `<SYMBOL>.parquet`, `period_start` / `period_end` are `None`). A file can hold days outside the requested range; filter it yourself. The SDK does not read Parquet.
- No data gives `[]`. Results are ordered oldest period first. A week that two listing requests both return is downloaded once.
- `overwrite=False` (default) keeps a file already on disk and does not download it (`already_existed=True`). That keeps the old copy of the current week/month, which may lack the newest data: pass `overwrite=True` to refresh.
- Files are downloaded one at a time. The first failure stops the call and raises; no partial list is returned. Finished files stay on disk, so a rerun with `overwrite=False` continues. Each file is written to a hidden `.part` file in `dest_dir` and then renamed; a killed process can leave a `.part` file behind. Files are created with mode `0600` (effective on Unix).
- Not checked against the live server.

`OHLCFile` (7 fields, no link and no token): `path` (absolute, inside `dest_dir`), `symbol`, `timeframe`, `period_start`, `period_end` (`date | None`), `size_bytes`, `already_existed`.

Limits and configuration:
- `DownloadLimits` (`from ssi_sdk.models import DownloadLimits`), pass as `limits=` per call; the default of the service is `market_data.download_limits`. `max_file_bytes` 2 GiB (a larger file is cancelled), `max_requests` 60, `file_deadline_s` 1800 (30 minutes for the whole file, all tries and waits together; when it runs out the call fails with `APIError`, no retry, no new link). Values must be positive. `max_attempts` and `chunk_size` exist but are internal: do not set them.
- `Config.download_hosts` (default `()`): hosts besides the `api_url` host that a download link may point at. Needed only when the file server is on another host. Entries are `host` or `host:port` (ASCII, no scheme, path or user info, at most 16); an IP literal is accepted only when listed.

Security: the download link carries a one-time token, so the SDK never prints or stores it (not in logs, errors or `OHLCFile`). The access token is sent only to an https link on the `api_url` host or a `download_hosts` host (an http link only when `api_url` itself is http, for local testing); any other link raises `APIError` ("nothing was downloaded from this link"; in a call that needs several requests, files already saved from earlier requests stay in `dest_dir`). Redirects are not followed. Never add a host you do not trust to `download_hosts`.

Errors:

| Case | Raises |
|------|--------|
| bad input; or a local destination problem: `dest_dir` exists as a file, cannot be created or is not writable (checked before any request), the target path is a directory or another non-regular file, or the temporary file cannot be created (these two are found after the listing request) | `ValidationError` |
| network or server failure, a link that is not allowed, an empty or oversize file, deadline expired | `APIError` |
| an unexpected answer to the listing request (`files` null, missing or not a list, an entry that is not an object, a bad date), or a failed write while saving the file or a failed rename into place (for example a full disk) | `APIError` |
| 401 / 403 / 429 from the server | `AuthenticationError` / `ForbiddenError` / `RateLimitError` |
| `403214` (link wrong, expired or used) | one new link for that file, then `ForbiddenError` if it repeats |
| `429212` (too many parallel downloads) | waits (`Retry-After` when sent) and reuses the link; `RateLimitError` when tries run out |
| `404214` (file missing) | `APIError`, no retry |
| `503207` (server could not check the token) | new link and retry; `APIError` when tries run out |

A TLS or certificate failure is not retried. `error.headers` of a download-step error keeps only the key `retry-after` (lower case, unlike the server's `Retry-After` header): `{"retry-after": "<seconds>"}` when the server sent a plain whole number of at most 30 seconds, otherwise `{}`.

An error of the listing step (`GET data/file`) is cleaned like a download-step error before it reaches you: `response_body` is only `{"code": ..., "msg": ...}` (or `None`), where `msg` is the server text with `token=...`, `Bearer ...` and links hidden, control characters replaced by a space, cut at 200 characters. The server `code` is kept only when it matches `[0-9A-Za-z_-]{1,16}` (otherwise `error.code` is the HTTP status as text); this holds for `error.code` and `response_body`, but `str(error)` is the server message cleaned only of `token=...`, `Bearer ...`, links and control characters, so it can still show the raw server `code`. `error.headers` keeps only `retry-after`, `__cause__` and `__context__` are cleared, and a body nested too deep to parse (`RecursionError`) gives an `APIError` with the fixed message "The file listing could not be read".

Filtering the files is the caller's job. Example with pandas (install `pandas` and `pyarrow` yourself; the SDK does not depend on them). The name of the time column: see the schema supplied by the data provider.

```python
import pandas as pd
from ssi_sdk.enums import Timeframe

files = data.market_data.download_ohlc_by_range(
    "VNM", Timeframe.MINUTE_15, "2026/10/05", "2026/11/20", "./ohlc"
)
frames = [pd.read_parquet(f.path) for f in files]
if frames:
    df = pd.concat(frames, ignore_index=True)
    # filter on the time column from the provider's schema:
    # df = df[(df["<time column>"] >= start) & (df["<time column>"] <= end)]
```

Short examples (placeholders; use your own `dest_dir`):

```python
md = data.market_data
md.download_ohlc_by_date("VNM", Timeframe.MINUTE_1, "2026/12/01", "./ohlc")
md.download_ohlc_by_year("VNM", Timeframe.MINUTE_15, 2025, "./ohlc", overwrite=True)
md.download_ohlc_daily_history("VNM", "./ohlc")
# async: files = await data.market_data.download_ohlc_by_date(...)
```

### 4.2 Account: `AccountService` (`trading.account`)

| Method | Returns | Notes |
|--------|---------|-------|
| `get_account_info()` | `list[Account]` | accounts the token can use (`account_no`, `account_type`) |

### 4.3 Portfolio: `PortfolioService` (`trading.portfolio`)

`account_no` is required and must be non-empty (`ValidationError`). Never log it.

| Method | Returns | Notes |
|--------|---------|-------|
| `get_equity_balance(account_no)` | `EquityAccountBalance` | |
| `get_derivative_balance(account_no)` | `DerivativeAccountBalance` | |
| `get_equity_positions(account_no, query_summary=True)` | `list[EquityPosition]` | `[]` when none |
| `get_derivative_positions(account_no, query_summary=True)` | `AllDerivativePosition` | the annotation says `list[AllDerivativePosition]`, but it returns **one** `AllDerivativePosition` (empty when none) |
| `get_open_derivative_positions(account_no, query_summary=True)` | `list[DerivativePosition]` | `[]` when none |
| `get_closed_derivative_positions(account_no, query_summary=True)` | `list[DerivativePosition]` | `[]` when none |
| `get_today_orders(account_no, symbol=None, order_status=None)` | `list[Order]` | `order_status`: `OrderStatus` or its string value |
| `get_historical_orders(account_no, from_date, to_date, symbol=None, order_status=None)` | `list[Order]` | dates `YYYY/MM/DD` |
| `get_equity_ppmmr(account_no)` | `EquityPPMMR` | purchasing power / margin |
| `get_derivative_ppmmr(account_no)` | `DerivativePPMMR` | |

### 4.4 Orders over REST: `TradingService` (`trading.trading`)

Every write call is signed (`X-Signature`, RSA PKCS#1 v1.5 SHA-256, hex) over exactly the bytes sent, carries this machine's `deviceId`, and is sent **once** (no retry). `client_request_id` is the idempotency key: at most 20 characters (`MAX_CLIENT_REQUEST_ID_LENGTH`); omit it and the SDK generates a random one with a CSPRNG (read it back from the response). A key already used today raises `DuplicateRequestError` (HTTP 409).

| Method | Returns | Notes |
|--------|---------|-------|
| `place_order(account_no, symbol, side: OrderSide, quantity: int, price: PriceLike, order_type: OrderType, client_request_id=None)` | `PlaceOrderResponse` | any `OrderType` |
| `place_limit_order(account_no, symbol, side, quantity, price, client_request_id=None)` | `PlaceOrderResponse` | `OrderType.LO` |
| `place_market_order(account_no, symbol, side, quantity, client_request_id=None)` | `PlaceOrderResponse` | `OrderType.MTL`; can fill immediately |
| `place_ato_order(...)`, `place_atc_order(...)` | `PlaceOrderResponse` | same arguments as `place_market_order`; opening / closing auction |
| `modify_order_price(account_no, client_request_id, price)` | `ModifyOrderResponse` | price **or** quantity per call, never both (server code 400107) |
| `modify_order_price_by_order_id(account_no, order_id, price)` | `ModifyOrderResponse` | |
| `modify_order_quantity(account_no, client_request_id, quantity)` | `ModifyOrderResponse` | |
| `modify_order_quantity_by_order_id(account_no, order_id, quantity)` | `ModifyOrderResponse` | |
| `cancel_order(account_no, client_request_id)` | `CancelOrderResponse` | |
| `cancel_order_by_order_id(account_no, order_id)` | `CancelOrderResponse` | |
| `place_batch_orders(orders: list[BatchPlaceOrderItem])` | `BatchOrderResponse` | each item is a dict with the `place_order` keys (`account_no`, `symbol`, `side`, `quantity`, `price`, `order_type`, optional `client_request_id`); 1..`Config.max_batch_orders` items; all-or-nothing at the server; check every `results[i].success` |
| `cancel_batch_orders(orders: list[BatchCancelOrderItem])` | `BatchOrderResponse` | each item: `account_no` plus **exactly one** of `order_id` / `client_request_id` |
| `get_max_buy_sell(account_no, symbol, price)` | `MaxBuySellResponse` | |
| `get_max_buy_sell_at_market_price(account_no, symbol)` | `MaxBuySellResponse` | |

Batch errors: `ValidationError` (empty, too many, a bad item), `DuplicateRequestError` (batch id reused), `APIError` (for example 400111, request time outside the replay window).

### 4.5 Conditional orders (FCO) over REST: `TradingService` (`trading.trading`)

Validity window `from_date` / `to_date`: `"YYYY/MM/DD HH:MM:SS"` (time required), `from <= to`, at most 31 days, else `ValidationError`. `code` is the one-time code (OTP) when the account requires one for conditional orders; omitted when empty. `operator` accepts `FCOOperator` or its string value. Placing is signed and sent once.

| Method | Returns |
|--------|---------|
| `place_fco_gtd(account_no, symbol, side, quantity, price: PriceLike | OrderType, price_slip: NumberLike, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `place_fco_stop(account_no, symbol, side, quantity, stop_price, operator, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `place_fco_stop_limit(account_no, symbol, side, quantity, price, price_slip, stop_price, operator, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `place_fco_trailing_stop(account_no, symbol, side, quantity, active_price, trailing_amount, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `place_fco_trailing_stop_limit(account_no, symbol, side, quantity, active_price, trailing_amount, price_slip, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `place_fco_oco(account_no, symbol, side, quantity, tp_active_price, sl_active_price, tp_price, sl_price, tp_slip, sl_slip, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `place_fco_bull_bear(account_no, symbol, side, quantity, price, price_slip, tp_active_price, sl_active_price, tp_price, sl_price, tp_slip, sl_slip, from_date, to_date, code=None)` | `FCOPlaceResponse` |
| `cancel_fco(fco_id, code=None)` | `FCOCancelResponse` |
| `get_fco_by_account_no(account_no, page_index=None, page_size=None)` | `FCOListResponse` |
| `get_fco_by_symbol(account_no, symbol, page_index=None, page_size=None)` | `FCOListResponse` |
| `get_fco_by_status(account_no, process_status: FCOStatusLike | list[FCOStatusLike], page_index=None, page_size=None)` | `FCOListResponse` |
| `get_fco_by_date(account_no, from_date, to_date, page_index=None, page_size=None)` | `FCOListResponse` (dates only, `YYYY/MM/DD`; a time raises `ValidationError`) |
| `get_fco_by_id(account_no, fco_id)` | `FCOInfo | None` |
| `get_fco_order_book(fco_id, page_index=None, page_size=None)` | `FCOOrderBookResponse` |
| `get_fco_status_history(fco_id)` | `list[FCOStatusHistoryItem]` |

`NumberLike` = `Decimal | int | float`. Paging of the FCO lists: `page_index` / `page_size` (server defaults 1 / 10); read `pages_count` and loop yourself (there is no `iter_*` for FCO).

### 4.6 Streaming: `StreamingService` (`stream.streaming`)

One socket for market data (channel `DATA`) and trading events (channel `TRADING`). Behaviour (reconnect, close, limits) is in section 7.

Connection: `connect() -> None`, `disconnect() -> None`, `wait(timeout_ms: float | None = None) -> None` (block until closed), `ping(on_response=None, interval_ms=None)`, `list_subscription(timeout_ms=5000) -> dict[str, list[str]]` (server view, keys `"trading"` / `"data"`), `unsubscribe_all() -> dict[str, list[str]]`. Properties: `is_connected: bool`, `reconnect_count: int`, `last_error: Exception | None`, `last_close_info: CloseInfo | None`.

Callbacks (properties; set them before `connect()`; setting one does **not** subscribe):

| Callback | Receives |
|----------|----------|
| `on_data` | every market data message (`DataMessage` union, see 5.5) |
| `on_trading` | every trading message (`OrderStatusMessage`, `OrderMatchMessage`, `PortfolioMessage`, `FCOOrderUpdateMessage`, or a raw `dict` for an unknown event type) |
| `on_heartbeat` | `HeartbeatMessage` |
| `on_market_flag` | `MarketFlagMessage` |
| `on_index_summary` | `IndexSummaryMessage` |
| `on_order` | `OrderStatusMessage` |
| `on_order_match` | `OrderMatchMessage` (fills) |
| `on_portfolio` | `PortfolioMessage` |
| `on_connection` | `ConnectionEvent` (`state` in `connected`, `reconnected`, `disconnected`, `failed`; `reconnect_count`; `error`) |
| `on_close` | `CloseInfo` (server or network close only) |

Every `subscribe_*` takes an optional last argument `on_response: Callable[[dict], Any] | None = None` that receives the server **ack** (it never replaces `on_data`). All return `None`.

| Subscribe | Unsubscribe | Topic | Message |
|-----------|-------------|-------|---------|
| `subscribe_symbol_trade(symbols)` / `subscribe_trades` | `unsubscribe_symbol_trade` / `unsubscribe_trades` | `trade.<SYMBOLS>@tick`-style | `TradeMessage` |
| `subscribe_symbol_ohlcv(symbols, interval)` / `subscribe_candles` | `unsubscribe_symbol_ohlcv(symbols, interval)` / `unsubscribe_candles` | `trade.<SYMBOLS>@1m` | `IntervalMessage` (`interval`: `"tick"`, `"1m"`, `"5m"` or `Timeframe.MINUTE_1/MINUTE_5`; others raise `ValidationError`) |
| `subscribe_symbol_quote(symbols)` / `subscribe_quotes` | `unsubscribe_symbol_quote` / `unsubscribe_quotes` | `quote.` | `QuoteMessage` |
| `subscribe_symbol_room(symbols)` / `subscribe_foreign_room` | `unsubscribe_symbol_room` / `unsubscribe_foreign_room` | `room.` | `ForeignRoomMessage` |
| `subscribe_symbol_put_through(symbols)` / `subscribe_put_through` | `unsubscribe_symbol_put_through` / `unsubscribe_put_through` | `put.` | `PutMessage` |
| `subscribe_symbol_odd_lot(symbols)` / `subscribe_odd_lot` | `unsubscribe_symbol_odd_lot` / `unsubscribe_odd_lot` | `oddlot.` | `OddLotMessage` |
| `subscribe_symbol(symbols)` | `unsubscribe_symbol(symbols)` | trade + quote + room | as above |
| `subscribe_board(boards: list[Board])` / `subscribe_exchange_trades` | `unsubscribe_board` / `unsubscribe_exchange_trades` | trade + quote + room of every symbol of the boards | as above |
| `subscribe_index(indices)` / `subscribe_index_constituents` | `unsubscribe_index` / `unsubscribe_index_constituents` | trade + quote + room of the **members** of the indexes | as above |
| `subscribe_index_trade(indices, interval=None)` / `subscribe_index_ticks` | `unsubscribe_index_trade(indices, interval=None)` / `unsubscribe_index_ticks` | `trade.index.<code>` (ticks of the index itself; concrete codes, not `*`) | `IndexTickMessage` (or `IntervalMessage` with an interval) |
| `subscribe_index_summary(indices)` | `unsubscribe_index_summary(indices)` | `indexsummary.<code>` | `IndexSummaryMessage` |
| `subscribe_market(symbols)` / `subscribe_master_data` | `unsubscribe_market` / `unsubscribe_master_data` | `market.<symbol or board>` | `MarketDataMessage` (ceiling / floor / reference) |
| `subscribe_market_flag()` / `subscribe_session_flag` | `unsubscribe_market_flag()` / `unsubscribe_session_flag` | `market.flag` | `MarketFlagMessage` (ATO / LO / ATC ...) |
| `subscribe_order_status(account_no="*")` / `subscribe_orders` | `unsubscribe_order_status(account_no="*")` / `unsubscribe_orders` | `order.<account>` | `OrderStatusMessage` **and** `OrderMatchMessage` (fills); conditional-order updates (`fcoEvent`) arrive on `on_trading` as `FCOOrderUpdateMessage` |
| `subscribe_portfolio(account_no="*")` / `subscribe_positions` | `unsubscribe_portfolio` / `unsubscribe_positions` | `portfolio.<account>` | `PortfolioMessage` (derivative accounts) |

Names on the same row are aliases with identical behaviour. Topic rules: a filter such as `trade.ACB-SSI-HPG@tick` is a **list** of symbols (at most 100 distinct, each 1-64 letters/digits/`_`), not a range; it cannot be combined with `@*`; commas are refused; `order` / `portfolio` filters are `*` or one account key. `asset.*` and `margin.*` topics raise `ValidationError`. `order.*` needs a token that owns the account (otherwise the ack says `Denied (account)`, which is logged).

### 4.7 Trading WebSocket: `TradingWSService` (`ws = trading_ws(auth, **options)`)

Explicit opt-in: `Trading` and `Stream` never open it. `trading_ws(...)` connects before returning (raises `TradingWSError` if the server refuses after the upgrade: 401 token, 403 scope, 429 limit, 500). Call `ws.close()` (async: `await ws.close()`) when done. Order commands are signed (hex by default) and sent once; queries are not signed.

| Member | Returns | Notes |
|--------|---------|-------|
| `client` | `TradingWSClient` | set `ws.client.on_event = f(frame: dict)` to receive broadcast frames (order / portfolio events, acks without id) |
| `on_close` (property) | `CloseInfo` callback | once per server / network close |
| `last_close_info` (property) | `CloseInfo | None` | |
| `close()` | `None` | closes the socket and wakes waiting calls |
| `command(method, params)` | `TradingWSResponse` | any command, first response frame, no retry |
| `place_order(account_no, symbol, side, quantity, price, order_type, client_request_id=None)` | `PlaceOrderResponse` | returns the `PD` ack; the outcome comes as an order event |
| `amend_order(account_no, price=None, quantity=None, order_id=None, client_request_id=None)` | `ModifyOrderResponse` | price **or** quantity; exactly one id |
| `cancel_order(account_no, order_id=None, client_request_id=None)` | `CancelOrderResponse` | exactly one id |
| `place_batch_orders(orders)` / `cancel_batch_orders(orders)` | `BatchOrderResponse` | same items as REST; `success=True` only means *accepted*; final state comes as events |
| `batch_new_orders(orders)` / `batch_cancel_orders(orders)` | `TradingWSResponse` | raw form of the two above |
| `place_fco(params: GTDParams | StopParams | TrailingStopParams | OCOParams | BullBearParams)` | `FCOPlaceResponse` | same params classes as REST |
| `cancel_fco(fco_id, code=None)` | `FCOCancelResponse` | |
| `list_fco(account_no, fco_id=None, type=None, process_status=None, symbol=None, side=None, from_date=None, to_date=None, page_index=None, page_size=None)` | `TradingWSResponse` | dates only, `YYYY/MM/DD` |
| `fco_order_book(fco_id, page_index=1, page_size=10)` | `TradingWSResponse` | |
| `fco_status_history(fco_id)` | `TradingWSResponse` | |
| `subscribe_order_events(account_no)` / `unsubscribe_order_events(account_no)` | `None` | one explicit account (no `*`) |
| `subscribe_portfolio_events(account_no)` / `unsubscribe_portfolio_events(account_no)` | `None` | |
| `subscribe_order_events_with_ack(account_no, timeout_ms=None)` / `subscribe_portfolio_events_with_ack(...)` | `SubscribeAckResult` | waits for the ack (see 7.3) |
| `unsubscribe_all_events()` | `None` | |
| `query_position(account_no, query_summary=True)` | `TradingWSResponse` | |
| `query_max_buy_sell(account_no, symbol, price=None)` | `TradingWSResponse` | |
| `query_account_balance(account_no)` | `TradingWSResponse` | |
| `query_ppmmr_account(account_no)` | `TradingWSResponse` | |
| `query_order_book(account_no, from_date=None, to_date=None, symbol=None, order_status=None, page_index=None, page_size=None)` | `TradingWSResponse` | `from_date` **and** `to_date` are required (`ValidationError` before sending) |

`TradingWSClient` / `AsyncTradingWSClient` (lower level, `ws.client`): `connect()`, `close()`, `is_connected`, `last_close_info`, `rejection` (the post-upgrade refusal, if any), `request(method, params) -> TradingWSResponse`, `request_stream(method, params)` (queue of every frame with that id), `stream(method, params)` (context manager around `request_stream`), `next_response(waiting, timeout_ms=None)`, `forget(waiting)`, `subscribe(channel, topics)`, `subscribe_with_ack(channel, topics, timeout_ms=None) -> SubscribeAckResult`, `unsubscribe(channel, topics)`, `ping()`, attribute `on_event`.

Errors: `TradingWSError` (an error frame or a refusal; `.status`, `.error_code`, `.server_message`), `WebSocketError` (not connected, timeout, send failure, missing private key for a signed command), `ValidationError` (input refused locally).

### 4.8 Other public helpers

- `ssi_sdk.utils.redact`: `redact(data)` (copy with sensitive keys masked, recursive), `mask(value)` (keeps at most the last 4 characters), `mask_bearer(text)`, `safe_url(url)` (drops query, fragment, userinfo). Use them before logging anything from the SDK.
- `ssi_sdk.utils.get_device_id()`: this machine's id (sent with every order; not configurable).
- `ssi_sdk.utils.converter`: `format_price`, `to_price_decimal`, `to_decimal`, `pick`, `to_enum`, `is_no_content`, `to_int`, `to_float`, `to_opt_int`, `to_opt_float`, `parse_date`.
- `ssi_sdk.utils.datetime_formatter`: `convert_to_datetime_str(dt)` (`YYYY/MM/DD HH:MM:SS`), `convert_to_datetime(s)`, `today_date_str()`, `from_beginning_of_day()`, `from_end_of_day()`.
- `ssi_sdk.utils.id_generator.generate_request_id(size=20)`: CSPRNG id, valid as `client_request_id`.
- `ssi_sdk.models.trading_ws_ack`: `subscribe_ack_from_frame(frame)`, `clean_ack_text(text, limit=200)`.
- `TradingEvent.from_frame(frame)` / `TradingWSResponse.from_frame(frame)`: type a raw trading WebSocket frame (never raise).

---

## 5. Models and fields

All models are stdlib `@dataclass` classes in `ssi_sdk.models` (import from there). Response models are built with `from_dict` / `from_list`, which never raise on unfamiliar server data: an unknown enum value stays a raw `str`, a missing number is `0` / `0.0` (or `None` where the type says `| None`). Enum-typed fields are therefore typed `Enum | str | None`: compare with the enum member, and handle a plain string.

### 5.1 Auth

| Model | Fields |
|-------|--------|
| `Token` | `access_token: str` (hidden in `repr`), `token_type: str = "Bearer"`, `expires_at: int = 0` (epoch **seconds**), `refresh_token: str = ""` (hidden), `refresh_token_expires_at: int = 0`; properties `effective_expires_at`, `can_refresh`; `from_dict`, `to_dict` (contains the secrets: never log it) |
| `OTPResponse` | `message: str = ""`, `transaction_id: str | None` (hidden) |
| `TokenRequest`, `OTPRequest`, `RefreshTokenRequest` | request bodies built by the SDK; `api_secret`, `otp`, `transaction_id`, `refresh_token` are hidden in `repr` |

### 5.2 Market data

| Model | Fields |
|-------|--------|
| `OHLCData` | `symbol`, `trading_date: str`, `open_price`, `high_price`, `low_price`, `close_price: float | int`, `volume: int`, `value: float | int`; exact server text in `open_price_raw`, `high_price_raw`, `low_price_raw`, `close_price_raw`, `volume_raw`, `value_raw: str` |
| `MarketIndexes` | `index`, `index_name: str`, `board: Board | str | None`, `board_raw: str | None` |
| `MarketIndexSummary` | `trading_date: str`, `total_trade`, `total_match`, `total_deal: int`, `total_trade_value`, `total_match_value`, `total_deal_value`, `index_change`, `index_change_percent`, `index_value: float`, `total_advance_stock`, `total_decline_stock`, `total_steady_stock`, `total_ceiling_stock`, `total_floor_stock`, `total_prop_buy`, `total_prop_sell: int`, `total_prop_buy_value`, `total_prop_sell_value: float`, `total_buy_foreign`, `total_buy_foreign_value`, `total_sell_foreign`, `total_sell_foreign_value`, `net_purchases_foreign_volume`, `net_purchases_foreign_value: float | None`; a `<name>_raw: str` for each decimal field (14 of them) |
| `SecuritiesInfo` | `symbol`, `board: Board | str | None`, `index` (**deprecated, always `None`**), `symbol_name_vi`, `symbol_name_en`, `lot_size: int | None`, `maturity_date`, `first_trading_date`, `last_trading_date`, `cw_underlying_symbol`, `cw_exercise_price`, `cw_execution_ratio: float | None`, `listed_shares: int | None`, `icb_code`, `icb_name`, `i_index`, `i_nav`, `open_interest`, `settlement_price: float | None`, `stock_type`; `_raw` for `cw_exercise_price`, `cw_execution_ratio`, `i_index`, `i_nav`, `open_interest`, `settlement_price` |
| `SecuritiesSummary` | `symbol`, `trading_date`, `price_change`, `price_change_percent`, `open_price`, `high_price`, `low_price`, `close_price`, `average_price: float`, `total_match: int`, `total_match_value: float`, `total_buy: int`, `total_trade_buy: float`, `total_sell: int`, `total_trade_sell: float`, `total_foreign_buy`, `total_foreign_sell`, `remain_foreign_room`, `total_foreign_room`, `total_deal: int`, `total_foreign_buy_value`, `total_foreign_sell_value`, `total_deal_value`, `open_interest`, `settlement_price: float`; `ceiling`, `floor`, `ref_price` (**deprecated, always `None`**, use `get_master_data`); 15 `_raw` fields |
| `MasterData` | `board: Board | str | None`, `symbol`, `trading_date: str`, `ceiling`, `floor`, `ref_price: float` |
| `CorporateAction` | `symbol`, `event_title`, `exright_date`, `record_date`, `issue_date`, `exchange`, `ratio: str` |
| `OHLCFile` | `path: str`, `symbol: str`, `timeframe: Timeframe`, `period_start: date \| None`, `period_end: date \| None`, `size_bytes: int`, `already_existed: bool`; one downloaded OHLC Parquet file, no link and no token (see 4.1a) |
| `DownloadLimits` | `max_file_bytes: int` (2 GiB), `max_requests: int` (60), `file_deadline_s: float` (1800); internal: `max_attempts`, `chunk_size`; limits of one file download call (`limits=` or `download_limits`) |

`*_raw` fields (41 in total on `OHLCData`, `MarketIndexSummary`, `SecuritiesInfo`, `SecuritiesSummary`): the numeric fields are approximate floats; for an exact value use `Decimal(x.close_price_raw)` (standard `decimal.Decimal`). A raw field is `""` when the server did not send the value.

### 5.3 Account and portfolio

| Model | Fields |
|-------|--------|
| `Account` | `account_no: str`, `account_type: AccountType | str | None` |
| `EquityAccountBalance` | `account_no`, `account_balance`, `total_debt`, `interest_loan`, `overdue_fee_loan`, `withdrawable`, `on_hold_cash`, `sell_unmatched`, `sell_t0/t1/t2`, `buy_unmatched`, `buy_t0/t1/t2`, `advance_cash_t0`, `advance_cash_t1`, `hold_subscription`, `dividend` (all `float`); `has_interest_loan`, `has_overdue_fee_loan`, `has_advance_cash_t0`, `has_advance_cash_t1`, `has_dividend: bool` (tell "0" from "not sent": the server sends `null` for these on equity accounts) |
| `DerivativeAccountBalance` | `account_no`, `account_balance`, `fee`, `commission`, `interest`, `ext_interest`, `loan`, `delivery_amount`, `floating_pl`, `trading_pl`, `total_pl`, `withdrawable`, `cash_ssi`, `valid_non_cash_ssi`, `withdrawable_ssi`, `cash_vsdc`, `valid_non_cash_vsdc`, `withdrawable_vsdc` (`float`); properties `cash_withdrawable_ssi`, `cash_withdrawable_vsdc` |
| `EquityPosition` | `account_no`, `symbol`, `quantity`, `block_quantity`, `dividend_quantity`, `buying_quantity`, `bought_quantity`, `selling_quantity`, `sold_quantity`, `t1_sell_quantity`, `t2_sell_quantity`, `t1_buy_quantity`, `t2_buy_quantity`, `mortgage_quantity`, `sellable_quantity`, `restricted_quantity: int`, `cost_price: float` |
| `DerivativePosition` | `account_no`, `symbol`, `long`, `short`, `net: int`, `bid_avg_price`, `ask_avg_price`, `trade_price`, `floating_pl`, `trading_pl: float` |
| `AllDerivativePosition` | `open_positions`, `closed_positions: list[DerivativePosition]`, `account_no` |
| `Position` | `equity: list[EquityPosition]`, `derivative: AllDerivativePosition` (never `None` since 3.4.2) |
| `EquityPPMMR` | `float` fields (all default `0.0`): `purchasing_power`, `ee`, `ee50`..`ee90`, `margin_ratio`, `margin_call`, `total_assets`, `total_equity`, `lmv*`, `collateral_*`, `call_*`, `buy_*`/`sell_*`, `*_ssi` variants, ... (see `ssi_sdk/models/portfolio.py`) |
| `DerivativePPMMR` | `float` fields (all default `0.0`): `account_balance`, `fee`, `loan`, `floating_pl`, `trading_pl`, `total_pl`, `marginable`, `withdrawable`, `ee_ssi`, `ee_vsdc`, `margin_req_*`, `account_ratio_*`, `used_limit_warning_level1..3_*`, `margin_call_*`, `total_equity`, ... |
| `Order` | `account_no`, `client_request_id`, `order_id: str`, `symbol`, `side: OrderSide | str | None`, `order_type: OrderType | str | None`, `price: int | float | OrderType | str` (ATO / ATC / MP orders come back as the word, e.g. `"ATO"`), `avg_price: int | float`, `quantity`, `filled_quantity`, `cancel_quantity: int`, `os_quantity: int | None` (always `None`: the server does not send it), `status: OrderStatus | str | None`, `input_time`, `modify_time`, `message: str` |
| `OrderBook` | `orders: list[Order]`, `total_orders: int` |

### 5.4 Orders and FCO

| Model | Fields |
|-------|--------|
| `PlaceOrderResponse` | `order_id: str` (always `str`, `""` when null), `client_request_id: str`, `status: OrderStatus | str` |
| `ModifyOrderResponse` | `client_modify_id`, `order_id`, `client_request_id: str`, `status` |
| `CancelOrderResponse` | `client_cancel_id`, `order_id`, `client_request_id: str`, `status` |
| `MaxBuySellResponse` | `account_no`, `symbol: str`, `max_buy_quantity`, `max_sell_quantity: int`, `margin_ratio: str | None`, `purchasing_power: int | None`; `purchase_power` is a **deprecated** alias property (string, `""` when absent) |
| `BatchOrderResponse` | `batch_request_id: str`, `results: list[BatchOrderResult]` |
| `BatchOrderResult` | `client_request_id`, `order_id`, `status`, `success: bool` (`True` only for JSON `true`), `error_code`, `error_message`, `client_cancel_id` |
| `BatchPlaceOrderItem` (TypedDict) | `account_no`, `symbol`, `side: OrderSide`, `quantity: int`, `price: PriceLike | None`, `order_type: OrderType`, `client_request_id: str` |
| `BatchCancelOrderItem` (TypedDict) | `account_no` plus exactly one of `order_id` / `client_request_id` |
| `FCOPlaceResponse` | `fco_id: str` |
| `FCOCancelResponse` | `fco_id: str`, `username: str` (hidden in `repr`; identifies a person, never log) |
| `FCOListResponse` | `page_index`, `page_size`, `items_count`, `pages_count: int`, `fco_list: list[FCOInfo]` |
| `FCOInfo` | `fco_id`, `client_id` (hidden in `repr`), `account_no`, `quantity: int`, `price: str`, `price_slip: float | None`, `symbol`, `type: FCOType | str | None`, `from_date`, `to_date`, `matched_quantity: int`, `is_place_order: bool`, `status: FCOStatus | str | None`, `detail`, `params: FCOParams | None`, `order_type` |
| `FCOParams` | `stop_price`, `active_price`, `trailing_amount`, `tp_active_price`, `sl_active_price`, `tp_slip`, `sl_slip: float | None`, `side`, `tp_price`, `sl_price: str | None`, `operator: FCOOperator | str | None` |
| `FCOOrderBookResponse` | paging fields + `order_book: list[FCOOrder]` |
| `FCOOrder` | `fco_id`, `account_no`, `quantity`, `price: str`, `symbol`, `side`, `order_type`, `is_main_order`, `is_attached_order: bool`, `created_time`, `updated_time`, `unique_id`, `order_id: str` (`""` when missing), `matched_quantity`, `os_quantity: int`, `avg_price: float`, `status: OrderStatus | str | None`, `detail`, `type` |
| `FCOStatusHistoryItem` | `state`, `time: str`, `code: str | None`, `detail` |
| `GTDParams`, `StopParams`, `TrailingStopParams`, `OCOParams`, `BullBearParams` | request params for `TradingWSService.place_fco` (same fields as the `place_fco_*` arguments; `device_id` and `user_agent` are filled by the SDK) |

### 5.5 Stream messages (`ssi_sdk.models`)

| Message | Fields |
|---------|--------|
| `TradeMessage` | `type`, `trading_time`, `symbol`, `price: int | float`, `quantity: int`, `side: str`, `total_volume: int`, `open`, `high`, `low`, `avg: int | float | None` |
| `IntervalMessage` | `type` (always `DataType.TRADE`), `interval_time`, `trading_time`, `symbol`, `open`, `high`, `low`, `close: int | float` (`0` when missing), `volume: int` |
| `IndexTickMessage` | `symbol`, `board`, `status`, `trading_time`, `value`, `change`, `change_percent`, `advances`, `declines`, `no_change`, `ceilings`, `floors`, `total_match_value`, `total_match_quantity`, `total_put_value`, `total_put_quantity`, `total_quantity`, `total_value` (`int | float | None`), `raw: dict` (hidden in `repr`) |
| `QuoteMessage` | `trading_time`, `symbol`, `bid_prices`, `ask_prices: list[float]`, `bid_volumes`, `ask_volumes: list[int]` |
| `ForeignRoomMessage` | `trading_time`, `symbol`, `total_room`, `current_room`, `buy_quantity`, `buy_value`, `sell_quantity`, `sell_value: int` |
| `PutMessage` | `trading_time`, `symbol`, `price: float`, `quantity`, `total_quantity`, `total_value: int` |
| `OddLotMessage` | `trading_time`, `symbol`, `price`, `quantity`, bid/ask price and volume lists |
| `MarketDataMessage` | `symbol`, `board`, `trading_time`, `ceiling`, `floor`, `ref_price: int | float | None` |
| `MarketFlagMessage` | `board`, `trading_time`, `flag: str` |
| `IndexSummaryMessage` | `index: str`, `data: dict`; `get(*keys, default=None)` returns the first key present |
| `MarketStatusMessage` | `market`, `status`, `trading_date` |
| `HeartbeatMessage` | `method`, `channel`, `status`, `message` |
| `OrderStatusMessage` | `account_no`, `client_request_id`, `order_id`, `symbol`, `side`, `order_type`, `price: Decimal | str`, `avg_price: Decimal | str`, `quantity`, `os_quantity`, `filled_quantity`, `cancel_quantity: int`, `status: OrderStatus | str | None`, `input_time`, `modified_time` (property `modify_time` = same), `message` (the server's `rejectReason`), `reject_reason`, `system_request_id`, `error_code` (always empty today), `error_message`, `notify_id` (`"0"` for 0, `""` when missing), `connection_id` |
| `OrderMatchMessage` | `notify_id`, `connection_id`, `client_request_id`, `order_id`, `symbol`, `side`, `account_no`, `match_price: Decimal | str`, `match_qty: int`, `match_time` |
| `PortfolioMessage` | `account_no`, `total_asset`, `cash_balance`, `stock_value`, `bid_avg_price`, `ask_avg_price`, `trade_price`, `market_price`, `floating_pl`, `trading_pl: float | None`, `symbol`, `long_qty`, `short_qty`, `net: int`, `position_type`, `notify_id`, `connection_id` |
| `FCOOrderUpdateMessage` | `fco_id`, `process_status: FCOStatus | str | None`, `matched_quantity`, `quantity: int`, `is_place_order: bool`, `symbol`, `price: str` (default `"0"`), `account_no`, `updated_time`, `status`, `message`, `username` (hidden in `repr`), `event_type`, `type` |

Prices on the order event messages are `Decimal` (or the raw string when it is not a number): keep them as `Decimal` in your code.

### 5.6 Trading WebSocket and connection types

| Type | Fields |
|------|--------|
| `TradingWSResponse` | `id`, `method: str`, `status: int = 200`, `result: Any`, `rate_limit: dict`, `received_time: int | None`, `server_processing_time: float | None` (ms) |
| `TradingEvent` | `channel: str`, `topic: str` (hidden), `data: Any` (hidden), `kind: TradingEventKind`; `TradingEvent.from_frame(frame)` (returns `None` for a non-event), `TradingEvent.kind_of(topic)` |
| `SubscribeAckResult` | `method`, `channel`, `status` (`"ok"` / `"error"`), `message` (built by the SDK), `subscribed: int | None`, `rejected: list[RejectedCategory]`, `partial: bool`, `unparsed: bool` |
| `RejectedCategory` | `category: str` (one of `"Invalid"`, `"Denied (scope)"`, `"Denied (account)"`, `"Rejected (subscription limit reached)"`), `count: int | None` |
| `CloseInfo` | `code: int`, `reason: str` (short, cleaned, informational only); property `is_normal` (1000 / 1001) |
| `ConnectionEvent` (`ssi_sdk.transport.reconnect`) | `state: str`, `reconnect_count: int`, `error: Exception | None` |

### 5.7 Hidden and sensitive fields

Left out of `repr` (`field(repr=False)`): `Config.api_secret`, `Config.private_key` (and `api_key` masked), `Token.access_token`, `Token.refresh_token`, `TokenRequest.api_secret/otp/transaction_id`, `OTPRequest.api_secret`, `RefreshTokenRequest.refresh_token`, `OTPResponse.transaction_id`, `FCOInfo.client_id`, `FCOCancelResponse.username`, `FCOOrderUpdateMessage.username`, `IndexTickMessage.raw`, `TradingEvent.topic`, `TradingEvent.data`. Still visible in `repr`: account numbers on most models, `AccountBalanceRequest.client_id`, `PositionsRequest.client_id`. Do not log model objects wholesale; log only the fields you need, masked (`ssi_sdk.utils.redact.mask`).

### 5.8 Other public classes in `ssi_sdk.models`

Wrappers and request DTOs that the SDK uses internally. No public method takes one of them as a parameter: the methods take plain arguments, build the DTO and send its `to_dict()` as query parameters or JSON body. You do not need to build them.

| Class | Fields | Role |
|-------|--------|------|
| `AccountBalance` | `equity` (`EquityAccountBalance` or `None`), `derivative` (`DerivativeAccountBalance` or `None`) | wrapper parsed from the balance response; `get_equity_balance` / `get_derivative_balance` return the inner object |
| `PPMMR` | `equity` (`EquityPPMMR` or `None`), `derivative` (`DerivativePPMMR` or `None`) | wrapper parsed from the PPMMR response; `get_equity_ppmmr` / `get_derivative_ppmmr` return the inner object |
| `DownloadData` / `DownloadDataRequest` | `data`, `total_count` / `symbol`, `timeframe` | not used by any method (the file downloads return `OHLCFile`, see 4.1a) |
| `OHLCRequest` | `symbol`, `from_date`, `to_date`, `timeframe`, `page`, `size` | query of the OHLC methods (built by the SDK) |
| `SecuritiesInfoRequest` | `symbol`, `board`, `index` | query of the securities info methods (built by the SDK) |
| `SecuritiesSummaryRequest` | `from_date`, `to_date`, `symbol`, `index`, `page`, `size` | query of the securities summary methods (built by the SDK) |
| `MasterDataRequest` | `from_date`, `to_date`, `page`, `size` | query of the master data methods (built by the SDK) |
| `CorporateActionsRequest` | `from_date`, `to_date`, `symbol`, `language`, `page`, `size` | query of the corporate actions methods (built by the SDK) |
| `MarketIndexesRequest` | `board` | query of the market index list (built by the SDK) |
| `MarketIndexSummaryRequest` | `index`, `board`, `trading_date` | query of the index summary methods (built by the SDK) |
| `OrderBookRequest` | `account_no`, `from_date`, `to_date`, `page`, `size`, `symbol`, `order_status` | query of the REST order book (built by the SDK) |
| `PPMMRRequest` | `account_no` | query of the PPMMR methods (built by the SDK) |
| `PlaceOrderRequest` | `account_no`, `symbol`, `side`, `quantity`, `price`, `order_type`, `client_request_id`, `device_id`, `user_agent` | body of a new order (built by the SDK) |
| `ModifyOrderRequest` | `account_no`, `quantity`, `price`, `order_id`, `client_modify_id`, `client_request_id`, `device_id`, `user_agent` | body of a modify (built by the SDK) |
| `CancelOrderRequest` | `account_no`, `order_id`, `client_request_id`, `client_cancel_id`, `device_id`, `user_agent` | body of a cancel (built by the SDK) |
| `BatchOrderRequest` | `batch_request_id`, `batch_request_time`, `orders` | body of the REST batch place / cancel (built by the SDK) |
| `MaxBuySellRequest` | `account_no`, `symbol`, `price` | query of the max buy / sell methods (built by the SDK) |
| `FCOListRequest` | `account_no`, `fco_id`, `type`, `process_status`, `symbol`, `side`, `from_date`, `to_date`, `page_index`, `page_size`, `extra_params` | query of the FCO list (built by the SDK) |
| `FCOCancelRequest` | `fco_id`, `device_id`, `user_agent`, `code` | FCO cancel payload, REST and trading WebSocket (built by the SDK) |
| `FCOOrderBookRequest` | `fco_id`, `page_index` (default 1), `page_size` (default 10) | FCO order book query, REST and trading WebSocket (built by the SDK) |
| `FCOStatusHistoryRequest` | `fco_id` | query of the FCO status history (built by the SDK) |
| `RequestMessage` | `method`, `channel`, `topics` | subscribe / unsubscribe frame of the stream (built by the SDK) |

`TradingMessage` (also in `ssi_sdk.models`) is a type alias, not a class: `OrderStatusMessage | OrderMatchMessage | PortfolioMessage | FCOOrderUpdateMessage | dict[str, Any]`, the argument type of the stream `on_trading` callback.

---

## 6. Enums, constants, error codes

### 6.1 Enums (`from ssi_sdk.enums import ...`)

Most enums subclass `BaseEnum`, which adds `from_value(value)` (returns the member or `None`, never raises).

| Enum | Members (name = value) |
|------|------------------------|
| `OrderSide` | `BUY="B"`, `SELL="S"` |
| `OrderType` | `ATO`, `ATC`, `LO`, `MTL`, `MP`, `MOK`, `MAK`, `PLO` (value = name) |
| `OrderStatus` | `PENDING="PD"`, `PENDING_APPROVAL="WA"`, `READY="RS"`, `SENT="SD"`, `QUEUED="QU"`, `FILLED="FF"`, `PARTIAL_FILLED="PF"`, `PARTIAL_CANCELLED="FFPC"`, `PENDING_MODIFY="WM"`, `PENDING_CANCEL="WC"`, `CANCELLED="CL"`, `REJECTED="RJ"`, `EXPIRED="EX"`, `PRE_SESSION="IAV"`, `SOI`, `PAS`, `CPL`, `REQUESTED="RQ"`, `ERROR="ERR"` |
| `Board` | `HOSE`, `HNX`, `UPCOM`, `DERIVATIVES` |
| `Timeframe` (plain `Enum`) | `MINUTE_1="1m"`, `MINUTE_3="3m"`, `MINUTE_5="5m"`, `MINUTE_15="15m"`, `HOUR_1="1h"`, `DAY_1="1d"`, `WEEK_1="1w"`, `MONTH_1="1M"`. `ALLOWED_TIMEFRAMES` = the first six (REST OHLC); the stream accepts only tick / 1m / 5m |
| `AccountType` | `EQUITY="Cash"`, `EQUITY_MARGIN="Margin"`, `DERIVATIVE="Derivative"` |
| `FCOType` | `GTD="gtd"`, `STOP="stop"`, `STOP_LIMIT="stop_limit"`, `TRAILING_STOP="trailing_stop"`, `TRAILING_STOP_LIMIT="trailing_stop_limit"`, `OCO="oco"`, `BULL_BEAR="bullbear"` |
| `FCOOperator` | `GREATER`, `GREATER_OR_EQUAL`, `LESSER`, `LESSER_OR_EQUAL`, `EQUAL` (values lower case, e.g. `"greater_or_equal"`) |
| `FCOStatus` | `INIT`, `WAIT`, `TRI`, `TRIT` (triggered, then **cancelled**; not "in progress"), `TER`, `FIS`, `WC`, `EXP`, `ERR` |
| `StreamingChannel` | `DATA`, `HEARTBEAT`, `TRADING` |
| `StreamingMethod` | `SUBSCRIBE="subscribe"`, `UNSUBSCRIBE="unsubscribe"`, `PING_PONG="ping_pong"`, `LIST_SUBSCRIPTION="list_subscription"` |
| `StreamingType` | `ORDER="orderEvent"`, `ORDER_MATCH="orderMatchEvent"`, `PORTFOLIO="clientPortfolioEvent"`, `FCO_ORDER="fcoEvent"` |
| `DataType` | `QUOTE`, `TRADE`, `ODD_LOT="oddlot"`, `MARKET`, `ROOM`, `PUT`, `INDEX_SUMMARY="indexsummary"` |
| `DataTopic` | topic prefixes: `"quote."`, `"trade."`, `"oddlot."`, `"market."`, `"indexsummary."`, `"room."`, `"put."` |
| `HTTPStatus` (`IntEnum`) | `OK=200`, `NO_CONTENT=204`, `BAD_REQUEST=400`, `UNAUTHORIZED=401`, `FORBIDDEN=403`, `NOT_FOUND=404`, `UNPROCESSABLE_ENTITY=422`, `TOO_MANY_REQUESTS=429`, `INTERNAL_SERVER_ERROR=500`, `BAD_GATEWAY=502`, `SERVICE_UNAVAILABLE=503`, `GATEWAY_TIMEOUT=504` |
| `TradingEventKind` (`from ssi_sdk import`) | `ORDER="order"`, `PORTFOLIO="portfolio"`, `UNKNOWN="unknown"` |

Type aliases: `FCOTypeLike`, `FCOOperatorLike`, `FCOStatusLike` (enum or its literal string), `StreamInterval = Literal["tick", "1m", "5m"]` (`ssi_sdk.services.streaming`), `PriceLike`, `NumberLike` (`ssi_sdk.models.trading`).

### 6.2 Public constants (`ssi_sdk.constant`, values in ms where the name ends in `_MS`)

| Constant | Value | Meaning |
|----------|-------|---------|
| `DEFAULT_TIMEOUT_MS` / `DEFAULT_MAX_RETRIES` / `DEFAULT_RETRY_DELAY_MS` | 60000 / 5 / 2000 | `Config` defaults |
| `DEFAULT_MAX_GET_RETRIES` / `MAX_GET_RETRIES_LIMIT` | 3 / 10 | GET retry default and maximum |
| `DEFAULT_RATE_LIMIT_PER_SECOND` | 10 | client throttle |
| `RATE_LIMIT_MAX_RETRIES` / `RATE_LIMIT_DEFAULT_WAIT_MS` / `RATE_LIMIT_MAX_WAIT_MS` | 3 / 1000 / 30000 | GET replay after 429 |
| `MAX_BATCH_ORDERS` | 20 | `Config.max_batch_orders` default |
| `MAX_CLIENT_REQUEST_ID_LENGTH` | 20 | idempotency key length |
| `TOKEN_EXPIRY_SKEW_MS` | 30000 | token treated as expired this early |
| `DEFAULT_OTP_POLL_INTERVAL_MS` / `DEFAULT_OTP_POLL_MAX_WAIT_MS` | 5000 / 60000 | Smart OTP polling |
| `DEFAULT_SIZE` / `DEFAULT_PAGE` | 1000 / 1 | REST paging |
| `CORPORATE_ACTIONS_MAX_DAYS` / `CORPORATE_ACTIONS_PAGE_SIZES` / `CORPORATE_ACTIONS_LANGUAGES` | 5 / (10, 20, 50, 100) / ("vn", "en") | corporate actions limits |
| `WS_RECONNECT_MAX_DELAY_MS` | 60000 | longest reconnect backoff of the stream |
| `WS_RATE_LIMIT_BACKOFF_MS` / `WS_RATE_LIMIT_MAX_WAIT_MS` | 30000 / 180000 | stream wait after a 429 refusal: at least 30 s, at most 3 min |
| `WS_TOKEN_REFRESH_LEAD_MS` | 60000 | stream reconnects with a fresh token this long before expiry |
| `WS_TOKEN_REFRESH_MAX_WAIT_MS` | 86400000 | the refresh timer waits at most 24 h in one go, then re-checks |
| `WS_TOKEN_REFRESH_MIN_INTERVAL_MS` | 30000 | two proactive refreshes of one stream are at least 30 s apart |
| `WS_PING_INTERVAL_MS` / `WS_IDLE_TIMEOUT_MS` | 20000 / 60000 | sync stream ping period, and the longest silence (no frame at all) before the socket is dropped (fixed, not in `Config`) |
| `WS_MAX_FRAME_BYTES` | 4000 | the SDK splits a larger subscribe request (its own precaution) |
| `DEFAULT_API_URL`, `DEFAULT_STREAMING_URL`, `DEFAULT_TRADING_API_DOMAIN`, `DEFAULT_TRADING_WS_DOMAIN`, `TRADING_WS_PATH` | see 2.1 | endpoints |
| `EP_*` | `/api/v3/...` | REST paths (for reference; call the service methods instead) |

### 6.3 Exceptions (`from ssi_sdk import ...`)

```
SSIError                       (message, code, status_code, response_body (redacted), headers)
+-- AuthenticationError        HTTP 401 and auth failures
|   +-- ForbiddenError         HTTP 403 / stream {"code": 403}
|   +-- SmartOTPPendingError   HTTP 202 / 401114
|   +-- SmartOTPRejectedError  HTTP 401 / 403 with 401113 / 401115 / 401116
|   +-- ReauthenticationRequired
+-- APIError                   any other server error
|   +-- DuplicateRequestError  HTTP 409 (clientRequestId / batchRequestId reused today)
+-- RateLimitError             HTTP 429 (retry_after_ms, limit, remaining)
+-- ValidationError            input refused locally; nothing was sent
+-- WebSocketError             socket errors, timeouts, not connected
    +-- TradingWSError         trading WebSocket error frame (status, error_code, server_message)
```

`APIError.code` is the server's code (for example `400107`) when the body has one, else the HTTP status as a string; `status_code` is always the HTTP status. `ServerErrorCode.from_value(code)` names a code (unknown: `None`).

### 6.4 `ServerErrorCode` (`ssi_sdk.enums`)

Four pairs share one value (aliases): 400104, 401105, 401114, 401013. Meanings come from the member names and SDK docstrings; some codes mean something else on another API, so branch on the number **and** the API you called.

| Code | Name(s) | Meaning |
|------|---------|---------|
| 400101 | `CREDENTIAL_NOT_LINKED_TO_CLIENT` | api key not linked to a client |
| 400102 / 400103 | `TWO_FA_INFO_ERROR` / `TWO_FA_INFO_MISSING` | 2FA setup problem |
| 400104 | `OTP_SEND_FAILED` / `SYMBOL_REQUIRED` | OTP could not be sent (auth) / symbol missing (data) |
| 400171 | `PUSH_APPROVAL_CREATE_FAILED` | Smart OTP push could not be created |
| 401100 | `OTP_VERIFICATION_FAILED` | wrong OTP |
| 401101 - 401104 | `REFRESH_TOKEN_INVALID`, `REFRESH_CLIENT_MISSING`, `REFRESH_TOKEN_REVOKED_OR_EXPIRED`, `REFRESH_API_KEY_GONE` | refresh impossible: `ReauthenticationRequired` |
| 401105 | `INVALID_API_CREDENTIAL` / `TOKEN_WITHOUT_OTP` | bad credentials / token has no trading rights |
| 401106 - 401108 | `REFRESH_TOKEN_WRONG_TYPE`, `REFRESH_TOKEN_MISSING_JTI`, `REFRESH_TOKEN_MISSING_KEY_ID` | refresh impossible (on Data / Portal APIs these numbers are trading-OTP errors) |
| 401113 | `PUSH_APPROVAL_NOT_FOUND` | Smart OTP transaction unknown |
| 401114 | `PUSH_APPROVAL_PENDING` / `SMART_OTP_PENDING` | not approved yet |
| 401115 / 401116 | `PUSH_APPROVAL_REJECTED` / `PUSH_APPROVAL_FOREIGN_TRANSACTION` | rejected / belongs to another session |
| 401006 | `SIGNATURE_MISSING` | signature missing |
| 401008 | `SIGNATURE_BODY_EMPTY` | signed body empty |
| 401013 | `SIGNATURE_MISMATCH` / `SIGNATURE_INVALID` | signature does not match the bytes sent |
| 403100 | `NO_SCOPE_GRANTED` | token lacks the scope: `ForbiddenError` |
| 400107 | `MODIFY_PRICE_AND_QUANTITY` | price and quantity changed in one call |
| 400111 | `REPLAY_WINDOW_EXCEEDED` | request time outside the server's window (check the clock) |
| 400006 | `SYMBOL_INVALID_CHARACTERS` | |
| 400202 | `FROM_AFTER_TO` | |
| 400208 | `BOARD_NOT_ALLOWED` | |
| 400210 | `TIMEFRAME_NOT_SUPPORTED` | e.g. 1w / 1M |
| 400213 | `DATE_FORMAT_INVALID` | |
| 504207 / 504208 / 504209 | `INDEX_SUMMARY_NEEDS_ONE_OF`, `SECURITIES_INFO_NEEDS_ONE_OF`, `SECURITIES_SUMMARY_NEEDS_SYMBOL_XOR_INDEX` | missing / conflicting filter |
| 499 | `REQUEST_CANCELLED` | request cancelled |
| 500100 / 500101 | `TOKEN_CLIENT_ID_MISMATCH` / `TOKEN_SCOPES_CLAIM_MISSING` | token problems (internal trading errors on other APIs) |

---

## 7. Streaming and Trading WebSocket behaviour

### 7.1 Close information (both sockets)

`on_close` (on `stream.streaming` and on the trading WebSocket service) gets a `CloseInfo(code, reason)` once each time the **server or the network** ends the connection; `last_close_info` keeps the last one (`None` before the first). It is **not** called for your own `disconnect()` / `close()`, and not when the server refuses the handshake (HTTP 403, or close 1008 used as refusal): you get `AuthenticationError` / `ForbiddenError` / `TradingWSError` instead. `code` 1006 = dropped without a close frame, 1005 = close frame without a status; `reason` is short cleaned text, informational only. A coroutine callback runs on async clients only (a sync client closes it unrun). A callback that raises is logged and never stops the SDK.

### 7.2 Stream client (`Stream` / `AsyncStream`)

- Only `wss://`; the bearer token goes in the upgrade header. Each (re)connect gets its token from `auth.ensure_authenticated()`; after the server refuses the token, the next connect first refreshes it.
- `auto_reconnect=True` (default): a dropped socket is re-opened with exponential backoff and jitter (at most 60 s between tries) and the subscriptions still held are re-sent (at most 100 topics per channel are replayed; an unsubscribe without topics clears the channel). Messages missed while down are **not** replayed: after `on_connection` reports `reconnected`, re-read a snapshot over REST.
- 429 refusal (rate limited): the stream waits at least 30 s and at most 3 min (`WS_RATE_LIMIT_BACKOFF_MS` .. `WS_RATE_LIMIT_MAX_WAIT_MS`) before trying again.
- 403 refusal: the stream reconnects once with a freshly refreshed token; if refused again it stops with `ForbiddenError` (no further retry). When the stream gives up, `on_connection` gets `failed` and `last_error` holds the error.
- Proactive token refresh: the stream reconnects with a fresh token 60 s before the token expires. The timer waits at most 24 h in one go and then re-checks; two proactive refreshes of one stream are at least 30 s apart (the first one after `connect()` is not held), so an expiry still in the past after a refresh cannot cause a tight refresh + reconnect loop.
- The sync client pings every 20 s and does not require the pong in time. It drops the socket only after 60 s without any frame from the server (data, pong or ping), not counting time spent inside your callbacks (then reconnects if `auto_reconnect`). Fixed values.
- Frames that are not a JSON object are dropped (content never logged). A partly refused subscribe ack (`ok` with `Invalid` / `Denied` / `Rejected (subscription limit reached)`) logs one warning with category and count only.
- A subscribe request whose JSON would exceed 4000 bytes is split by the SDK.

### 7.3 Trading WebSocket (`trading_ws` / `async_trading_ws`)

- Frame: `{"id", "method", "params", "signature", "timestamp"}`. `params` is serialized **once**; that exact text is signed (RSA-SHA256, **hex** by default) and inserted verbatim. Signed methods: `order.place`, `order.amend`, `order.cancel`, `order.batchNew`, `order.batchCancel`, `fco.place`, `fco.cancel` (`MUTATING_METHODS`). Without a private key nothing is sent (`WebSocketError`, fail closed). Queries are not signed.
- `signature_encoding="auto"` (default) = hex. `"base64"` is used only when you set it.
- A command is sent **once**. When the server refuses its signature (401006 / 401008 / 401013) the `TradingWSError` goes straight to you; the SDK **never** re-sends it, in any mode and not in the other encoding. Do not re-send it yourself either: check the order book / events first.
- A command that times out (`request_timeout_ms`) raises `WebSocketError` and is **not** retried: it may already have been accepted. Reconcile through `order.<account>` events or `query_order_book`.
- One id may receive several frames (an immediate `PD` ack, later a frame with the order event); `place_order` returns the first, the rest goes to `client.on_event` or to `request_stream` queues.
- The server accepts the socket (HTTP 101) and may refuse **afterwards** with `{"code": 401|403|429|500, "msg"}`; `connect()` waits `handshake_grace_ms` for it and raises `TradingWSError`. The trading WebSocket does **not** reconnect by itself: on close, create a new one with `trading_ws(...)` (it fetches a fresh token through `ensure_authenticated`).
- Rate limit: with `respect_rate_limit=True` the client waits for the server's `resetMs` (at most `max_rate_limit_wait_ms`) when the last response said `remaining == 0`.
- Frames that are not a JSON object are dropped (a warning with the byte count only). Broadcast frames `{"channel", "topic", "data"}` go to `client.on_event`; type them with `TradingEvent.from_frame(frame)`.
- `subscribe_*_with_ack` / `client.subscribe_with_ack`: `status` is only `"ok"` / `"error"`; anything else raises `TradingWSError` with `error_code == "SUBSCRIBE_ERROR"`; no ack in time raises `WebSocketError`. Use `subscribed` / `rejected` / `partial` (a partial ack still has `status == "ok"`). Calls run one after another; never call them from `on_event` (that callback runs on the reader, which must receive the ack). The ack has no `id` (matched by method + channel), so after a timeout wait and check the subscription before subscribing the same channel again. A refusal frame during the wait raises `TradingWSError` with the server text as is: mask it before logging.
- Never logged by the SDK: params, signatures, tokens, account numbers. The upgrade request carries a browser-like `User-Agent` (the gateway firewall answers 403 to the bare library one).

---

## 8. Safety rules for generated integration code

1. **Secrets**: read `api_key`, `api_secret`, `private_key`, OTP from the environment or a vault; fail fast when missing (raise with the variable **name**, never the value). No secrets, tokens or real account numbers in source, tests, comments or default values; use placeholders such as `YOUR_ACCOUNT_NO` in examples.
2. **Never log** tokens (`access_token`, `refresh_token`), OTP / `transaction_id`, `api_secret`, `private_key`, signatures, account numbers, `client_id`, `username`. Do not log `Token.to_dict()`, raw request bodies, raw WebSocket frames or whole model objects. Mask first with `ssi_sdk.utils.redact` (`mask`, `redact`, `mask_bearer`, `safe_url`). Messages from `TradingWSError` and subscribe acks may contain account numbers: mask before logging.
3. **No automatic retry of money operations**: never wrap `place_*`, `modify_*`, `cancel_*`, `place_batch_orders`, `cancel_batch_orders`, `place_fco_*`, `cancel_fco` or any trading WebSocket command in a retry loop or a generic retry decorator. After a timeout, network error or 5xx the outcome is **unknown**: reconcile with `client_request_id` (`get_today_orders`, `query_order_book`, `order.<account>` events) before doing anything. Never resend under a new `client_request_id` to "try again". On `DuplicateRequestError` look the order up; do not resend.
4. **Idempotency**: pass your own `client_request_id` (<= 20 characters, unique per day; `generate_request_id()` is fine) and store it before sending, so you can reconcile.
5. **Prices and money**: use `decimal.Decimal` (or a decimal string) for prices you send; never build a price from a `float` calculation. Read exact values from `*_raw` fields (`Decimal(x_raw)`) or the `Decimal` fields of order events. Quantities are positive `int`. Do not format prices with `f"{float}"`.
6. **Errors**: catch specific exceptions first: `ForbiddenError` before `AuthenticationError`, `DuplicateRequestError` before `APIError`. `ValidationError` means nothing was sent: fix the input, do not retry. `ReauthenticationRequired`: ask the user for a new OTP. `RateLimitError`: wait `retry_after_ms` for reads; for writes, do not resend automatically. Show callers a generic message; keep server text out of user-facing errors unless masked.
7. **Fail closed**: if your own authorization, limit or signature check errors, deny the action. The SDK itself refuses to send an order without a valid private key or device id.
8. **Account ownership**: in a multi-user service never take `account_no` from an untrusted client without checking that the logged-in user owns it; the SDK trusts what you pass.
9. **Streams**: after `reconnected`, re-read state over REST. Do not treat a missing event as "order not filled". Keep callbacks short and non-blocking; a callback exception is logged and swallowed.
10. **Decisions stay with humans**: generated code must not decide investment advice, approve limits or transfers; it executes what an authorized person or an approved strategy requested.
11. **Batch limits**: keep batches within `Config.max_batch_orders`; raising that limit is a decision for the person who owns the order limits.
12. **OHLC file downloads**: never print, store or forward a download link (it carries a token; the SDK already hides it). Put only hosts you trust in `Config.download_hosts`. Treat `dest_dir` as untrusted input in a service (do not let a client choose it). Filter the returned files yourself: they can hold days outside the range.

---

## 9. Code examples

All values `YOUR_*` are placeholders. Secrets come from the environment.

### 9.1 Sync: configuration, login, market data

```python
import os
from ssi_sdk import Auth, Config, Data, ReauthenticationRequired
from ssi_sdk.enums import Timeframe

def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"missing environment variable {name}")
    return value

config = Config(api_key=require_env("SSI_API_KEY"), api_secret=require_env("SSI_API_SECRET"))

with Auth(config) as auth:
    try:
        auth.ensure_authenticated(otp=require_env("SSI_OTP"))     # OTP typed by the user
    except ReauthenticationRequired:
        raise SystemExit("a new OTP is needed")
    md = Data(auth).market_data
    bars = md.get_ohlc_all("YOUR_SYMBOL", Timeframe.DAY_1, "2026/11/01", "2026/11/30", ascending=True)
    for bar in bars:
        print(bar.trading_date, bar.close_price_raw)           # exact text; Decimal(bar.close_price_raw) for math
    summary = md.get_index_summary("VN30")
```

### 9.2 Sync: place a limit order once, reconcile on doubt

```python
import os
from decimal import Decimal
import httpx
from ssi_sdk import (APIError, Auth, AuthenticationError, Config, DuplicateRequestError,
                     ForbiddenError, RateLimitError, Trading, ValidationError)
from ssi_sdk.enums import OrderSide
from ssi_sdk.utils.id_generator import generate_request_id

config = Config(api_key=os.environ["SSI_API_KEY"], api_secret=os.environ["SSI_API_SECRET"],
                private_key=os.environ["SSI_PRIVATE_KEY"])
account_no = "YOUR_ACCOUNT_NO"

with Auth(config) as auth:
    auth.ensure_authenticated(otp=os.environ["SSI_OTP"])
    trading = Trading(auth)
    request_id = generate_request_id()          # store it before sending
    try:
        placed = trading.trading.place_limit_order(
            account_no, "YOUR_SYMBOL", OrderSide.BUY, 100, Decimal("27000"), client_request_id=request_id)
        print("accepted", placed.order_id, placed.status)
    except ValidationError as exc:
        print("input refused, nothing sent:", exc)
    except DuplicateRequestError:
        print("id already used today: look the order up, do not resend")
    except ForbiddenError:
        print("token lacks the trading scope")
    except AuthenticationError:
        print("session problem: re-authenticate, then reconcile before placing again")
    except RateLimitError as exc:
        print("rate limited; not resent automatically", exc.retry_after_ms)
    except APIError as exc:
        if exc.status_code is not None and exc.status_code < 500:
            print("rejected by the server:", exc.code)          # a definite answer; fix and decide
        else:
            print("server error: outcome unknown, reconcile before anything else")
    except httpx.TransportError:                                  # includes httpx.TimeoutException
        # unknown outcome: reconcile by client_request_id, never resend blindly
        orders = trading.portfolio.get_today_orders(account_no)
        match = [o for o in orders if o.client_request_id == request_id]
        print("found" if match else "not found yet; check again or watch order events")
```

### 9.3 Async: stream market data and order events

```python
import asyncio, os
from ssi_sdk import AsyncAuth, AsyncStream, Config

async def main() -> None:
    config = Config(api_key=os.environ["SSI_API_KEY"], api_secret=os.environ["SSI_API_SECRET"])
    async with AsyncAuth(config) as auth:
        await auth.ensure_authenticated(otp=os.environ["SSI_OTP"])
        s = AsyncStream(auth).streaming
        s.on_data = lambda m: print(type(m).__name__, getattr(m, "symbol", ""))
        s.on_order = lambda m: print("order", m.order_id, m.status)       # no account number in logs
        s.on_order_match = lambda m: print("fill", m.symbol, m.match_qty, m.match_price)
        s.on_market_flag = lambda m: print(m.board, m.flag)
        s.on_connection = lambda e: print("connection:", e.state)
        s.on_close = lambda info: print("closed", info.code)
        await s.connect()
        await s.subscribe_symbol_trade(["YOUR_SYMBOL"])
        await s.subscribe_market_flag()
        await s.subscribe_order_status("YOUR_ACCOUNT_NO")
        await s.wait()

asyncio.run(main())
```

### 9.4 Async: trading WebSocket

```python
import asyncio, os
from decimal import Decimal
from ssi_sdk import AsyncAuth, Config, TradingEvent, TradingWSError, async_trading_ws
from ssi_sdk.enums import OrderSide, OrderType

async def main() -> None:
    config = Config(api_key=os.environ["SSI_API_KEY"], api_secret=os.environ["SSI_API_SECRET"],
                    private_key=os.environ["SSI_PRIVATE_KEY"])
    async with AsyncAuth(config) as auth:
        await auth.ensure_authenticated(otp=os.environ["SSI_OTP"])
        ws = await async_trading_ws(auth)                     # signature_encoding="auto" = hex
        ws.client.on_event = lambda frame: print("event", (TradingEvent.from_frame(frame) or frame).__class__.__name__)
        try:
            ack = await ws.subscribe_order_events_with_ack("YOUR_ACCOUNT_NO")
            print("subscribed", ack.status, ack.partial)
            placed = await ws.place_order("YOUR_ACCOUNT_NO", "YOUR_SYMBOL", OrderSide.BUY, 100,
                                          Decimal("27000"), OrderType.LO)
            print("ack", placed.status)                      # final state comes as an order event
        except TradingWSError as exc:
            # 401006/401008/401013: signature refused; the SDK did not and you must not resend blindly
            print("refused", exc.status, exc.error_code)
        finally:
            await ws.close()

asyncio.run(main())
```

The sync forms are the same without `async` / `await`: `with Auth(config) as auth`, `Stream(auth).streaming`, `ws = trading_ws(auth)`, `ws.close()`.

---

## 10. Upgrading from 3.3.2, and known limitations

### 10.1 Upgrade notes (3.3.2 to 3.4.2, from `CHANGELOG.md`)

Two public names were removed: `download_ohlc_1minute` and `download_ohlc_1day` (they only ever raised `NotImplementedError`; see **Removed** below), so a call now raises `AttributeError`. Nothing else was removed or renamed, and every new parameter is optional and last, so other 3.3.2 code still imports and runs. These behaviour changes can still break it:

- **Data API fails closed**: `get_ohlc_*`, `get_securities_summary*`, `get_master_data*`, `get_corporate_actions*`, index and board methods raise `APIError` for a body with an error `code` instead of returning `[]` or the rows. Do not read an empty list as "error".
- **Positions never `None`**: `Position.equity` is always a list and `Position.derivative` always an `AllDerivativePosition`; `get_open/closed_derivative_positions` return `[]`. Replace `is None` checks with emptiness checks.
- **Dates checked before sending** (`ValidationError`): trading WebSocket `query_order_book` needs `from_date` and `to_date`; `get_fco_by_date` / `list_fco` take dates without time; `get_index_summary_historical` / `get_board_summary_historical` need a real `YYYY/MM/DD` date.
- **Field values / types**: `order_id` of `PlaceOrderResponse` / `ModifyOrderResponse` / `CancelOrderResponse` is always `str` (`""` for null); `FCOOrder.order_id` is `""` instead of `"None"`; `notify_id` 0 gives `"0"`; `FCOOrderUpdateMessage.price` defaults to `"0"`; `BatchOrderResult.success` is `True` only for JSON `true`.
- **Topic filters**: a symbol longer than 64 characters is refused before sending.
- `FCOStatus.TRIT` means triggered, then cancelled (not "in progress"). `ServerErrorCode` knows six more codes (401106, 401107, 401108, 499, 500100, 500101), so `from_value(x) is None` changes for them.
- **REST GET retried by default** (502/503/504, connection errors, timeouts): up to 4 calls and up to 15 s of extra waiting, each retry uses the rate limit. Writes are never retried. If you retry yourself or need a short total timeout, set `max_get_retries=0` (this turns off the retry on 502/503/504, connection errors and timeouts; a GET that gets HTTP 429 is still waited for and replayed up to 3 times, `RATE_LIMIT_MAX_RETRIES`).
- **Trading WebSocket signing**: `signature_encoding="auto"` signs as hex from the first command and no longer re-sends a refused command; you get `TradingWSError` (401006 / 401008 / 401013) at once. With `"base64"`, if every signed command fails this way, switch to `"auto"` or `"hex"`.
- New in 3.4.2: `Config.max_get_retries`, `Config.accept_language`, `ForbiddenError`, `on_close` / `last_close_info` / `CloseInfo`, the sync stream ping, trading WebSocket `place_batch_orders` / `cancel_batch_orders` (typed), `fco_order_book`, `subscribe_*_with_ack`, `SubscribeAckResult`, `TradingEvent`, `TradingWSResponse.server_processing_time`.
- **Removed**: `download_ohlc_1minute` and `download_ohlc_1day` (they only ever raised `NotImplementedError`); no alias, so a call now raises `AttributeError`. New: `download_ohlc_by_date`, `download_ohlc_by_range`, `download_ohlc_by_year`, `download_ohlc_daily_history`, `OHLCFile`, `DownloadLimits`, `Config.download_hosts` (see 4.1a). Not checked against the live server.
- Before production, test the sync stream client (new ping) and the sync trading WebSocket (new read path) against UAT.

### 10.2 Known limitations

- The OHLC file downloads (`download_ohlc_by_*`, `download_ohlc_daily_history`) have not been checked against the live server. They return whole weekly / monthly files that can hold days outside the range, and the SDK does not read Parquet.
- `get_ohlc_1week_historical` / `get_ohlc_1month_historical` and `Timeframe.WEEK_1` / `MONTH_1` on REST always raise `ValidationError` (server code 400210).
- `get_derivative_positions` is annotated `-> list[AllDerivativePosition]` but returns one `AllDerivativePosition`.
- `SecuritiesInfo.index` and `SecuritiesSummary.ceiling` / `floor` / `ref_price` are deprecated and always `None` (no warning when read); use `get_master_data()`. `MaxBuySellResponse.purchase_power` is a deprecated alias of `purchasing_power`.
- `Order.os_quantity` is always `None`; `OrderStatusMessage.error_code` is always empty today (read `reject_reason` / `error_message`).
- Placing some FCO types: the server currently insists on `price > 0` for OCO / MP / MOK / MTL legs; the SDK pads those fields, so a rejection there is a server issue.
- `Config.max_batch_orders` (20) is lower than the server's code default (50); the production server value is not confirmed.
- `AccountBalanceRequest.client_id` and `PositionsRequest.client_id` still show in `repr()`.
- `utils/retry.py` timeout retry has no configured cap after attempt 30 (needs a very large `max_retries`); GET waits are capped at 5 s each by the GET retry.
- `subscribe_with_ack`: the ack has no `id`; a late ack after a timeout can be taken by the next call on the same channel.
- `on_close` on the trading WebSocket may be called once if a close 1008 arrives before the wait for a 403 refusal frame ends, although `connect()` raises `TradingWSError`.
- A stream reconnect does not replay messages missed while the socket was down.
- Close-frame handling was checked with `websocket-client` 1.9.0 and `websockets` 13.1; with an older `websocket-client` a close without status may show as 1006 instead of 1005 (not tested).
- Nothing in this SDK release was verified against the live server.

---

## Appendix A. Working on the SDK itself

### A.1 Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"   # from the package index set in PIP_INDEX_URL
.venv/bin/ruff check ssi_sdk                   # lint (baseline: some pre-existing findings in untouched lines)
.venv/bin/ruff format --check ssi_sdk
python -m build                                # wheel + sdist
```

The version lives in `ssi_sdk/_version.py`. Do not bump it without the SDK owner's decision.

### A.2 Repository quirks

- **Line endings are CRLF** for everything under `ssi_sdk/`, `README.md`, `AGENT.md`, `CHANGELOG.md` and `API_METHODS.md`. A tool that rewrites a file with LF turns the whole file into a diff; preserve CRLF (new files too). Check with `tr -cd '\r' < file | wc -c` (the count equals the line count from `wc -l`).
- Nothing compares `API_METHODS.md` or the README with the code automatically: check them by hand.
- `ruff --fix` re-sorts imports and can explode `ssi_sdk/models/__init__.py` into a huge diff: do not run it there.
- README is Vietnamese; this file and docstrings are English.

### A.3 Rules for changes

1. Money path: every order / FCO carries `deviceId` (`get_device_id()`, not configurable); orders carry an idempotency key; never auto-retry `POST` / `PUT` / `DELETE`; prices go out as plain decimal strings (`format_price`); sign exactly the bytes sent and never re-serialize after signing; a missing or malformed `private_key` raises `ValidationError`.
2. Security: never log or put in an exception tokens, `api_secret`, `private_key`, OTP, `transactionId`, signatures, account numbers; keep `field(repr=False)` on secrets; TLS always, `wss://` only, bearer token only in the header.
3. Sync / async parity: change `Foo` and `AsyncFoo` together with the same signature; nothing checks the drift automatically.
4. Models: stdlib `@dataclass`, manual `to_dict` / `from_dict`, no new runtime dependencies without approval; optional fields `T | None = None`; new fields at the **end**. `from_dict` must never raise on unfamiliar server data (use `pick`, `to_enum`, `to_opt_int`, `to_opt_float`, `to_decimal`); validation lives in `utils/validator.py` and the services.
5. Protocol values are enums in your own code. Server oddities are handled once in helpers: `{"code": 204}` is "empty" (`is_no_content`), numbers arrive as strings, `expiresAt` is seconds.
6. Raise only `SSIError` subclasses for errors you handle. Renamed public members keep the old name as an alias that emits `DeprecationWarning`.
7. Every public method: Google-style docstring with every parameter under `Args:`, `Returns:`, `Raises:`. No behaviour hidden behind `__getattr__` or `**kwargs`. Annotate what the code accepts (`PriceLike`, `NumberLike`, `Literal` aliases, `TypedDict`).
8. A behaviour change updates `README.md`, `CHANGELOG.md` (mark **BREAKING**), `API_METHODS.md` (by hand) and this file; a money-path change must be checked by verifying the signature against the exact bytes sent.

### A.4 Where things live

| Task | Files |
|------|-------|
| new REST method | `services/<area>.py` (sync **and** `Async*`), models in `models/<area>.py`, endpoint in `constant.py` |
| OHLC file download | shared logic in `services/ohlc_download.py`; the four public methods in `services/market_data.py`; `OHLCFile` and `DownloadLimits` in `models/market_data.py`; `download_hosts` in `config.py` |
| response parsing | `models/*.from_dict` + `utils/converter.py` |
| input validation | `utils/validator.py`, service `_build_*` functions |
| streaming topic / message | `utils/topic.py`, `models/streaming.py`, `services/streaming.py` |
| reconnect / frame routing | `transport/reconnect.py`, `transport/dispatch.py`, `transport/websocket_client.py` |
| error mapping | `transport/rest_client.py`, `exceptions.py`, `enums/error.py` |
| signing | `utils/crypto.py` (RSA PKCS#1 v1.5 / SHA-256, hex; key = base64 of XML) |
