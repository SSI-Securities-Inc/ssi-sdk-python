"""Protocol constants for SSI SDK (fixed by server/spec, not user-configurable)."""

# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------
# Page size SDK requests are sent with. The server defaults to 10 and has no upper bound, so
# a large explicit size is chosen on purpose to cut round trips (and, for the order book,
# because the server pages it unreliably); it is always sent explicitly.
DEFAULT_SIZE = 1000
DEFAULT_PAGE = 1
# ---------------------------------------------------------------------------
# Rate Limiting & Retries
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT_MS = 60_000
DEFAULT_MAX_RETRIES = 5
DEFAULT_RETRY_DELAY_MS = 2_000  # base for exponential backoff
# A REST GET is retried on 502/503/504, connection errors and timeouts, this many times by
# default (``Config.max_get_retries``; 0 turns it off, more than the limit is refused).
DEFAULT_MAX_GET_RETRIES = 3
MAX_GET_RETRIES_LIMIT = 10
DEFAULT_RATE_LIMIT_PER_SECOND = 10
# The server states its quota in ``X-RateLimit-Limit`` and, on 429, ``Retry-After``; the REST client
# follows them. A 429 on a GET is waited out and retried this many times, never longer than this.
RATE_LIMIT_MAX_RETRIES = 3
RATE_LIMIT_DEFAULT_WAIT_MS = 1_000  # when the 429 carries no Retry-After (doubles per retry)
RATE_LIMIT_MAX_WAIT_MS = 30_000  # a longer wait is not taken silently: the RateLimitError is raised
WS_THREAD_JOIN_TIMEOUT_MS = 5_000

# ---------------------------------------------------------------------------
# HTTP Headers & Auth
# ---------------------------------------------------------------------------
HEADER_CONTENT_TYPE = "Content-Type"
HEADER_ACCEPT = "Accept"
HEADER_AUTHORIZATION = "Authorization"
HEADER_RETRY_AFTER = "Retry-After"
HEADER_RATE_LIMIT_LIMIT = "X-RateLimit-Limit"
HEADER_RATE_LIMIT_REMAINING = "X-RateLimit-Remaining"
HEADER_SIGNATURE = "X-Signature"
HEADER_USER_AGENT = "User-Agent"
CONTENT_TYPE_JSON = "application/json"
AUTH_SCHEME_BEARER = "Bearer "
DEFAULT_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# ---------------------------------------------------------------------------
# API Endpoints — Base URLs
# (HTTP status codes are defined in ssi_sdk.enums.HTTPStatus)
# ---------------------------------------------------------------------------
DEFAULT_API_URL = "https://api.ssi.com.vn"
DEFAULT_STREAMING_URL = "wss://stream.ssi.com.vn/ws/v3"
# Paths served by the trading API (orders, FCO, account, portfolio). They go to
# ``Config.trading_api_url``, which is ``api_url`` unless ``trading_api_domain`` is set.
TRADING_API_PATH_PREFIXES = ("/api/v3/trading", "/api/v3/account")
# Trading WebSocket (order entry over a socket). Nothing in the facade clients
# connects to it. Its domain differs from the market-data stream (SSI developer portal,
# "Kết nối WebSocket API": wss://api.ssi.com.vn/ws/v3/trading), so it has its own setting.
TRADING_WS_PATH = "/ws/v3/trading"
DEFAULT_TRADING_WS_DOMAIN = "wss://api.ssi.com.vn" + TRADING_WS_PATH
# Trading REST host. While ``Config.trading_api_domain`` is left at this default it follows
# ``api_url``, so changing only ``api_url`` (another environment) moves trading with it.
DEFAULT_TRADING_API_DOMAIN = DEFAULT_API_URL

# ---------------------------------------------------------------------------
# API Endpoints — Authentication
# ---------------------------------------------------------------------------
EP_ACCESS_TOKEN = "/api/v3/auth/token"
EP_REFRESH_TOKEN = "/api/v3/auth/refresh"
EP_REQUEST_OTP = "/api/v3/auth/requestOtp"

# Returned while a Smart OTP push-approval hasn't been confirmed on the
# device yet: HTTP 202 with body {"code": 401114, "msg": "Push-approval is
# pending"}. Confirmed against SSI FastConnect.
SMART_OTP_PENDING_STATUS = 202
SMART_OTP_PENDING_CODE = 401114

# Treat a token as expired this many milliseconds early so it never expires mid-request.
TOKEN_EXPIRY_SKEW_MS = 30_000

# Smart OTP codes after which polling can never succeed (rejected / expired / unknown
# transaction): stop immediately instead of polling on.
SMART_OTP_TERMINAL_CODES = frozenset({401113, 401115, 401116})

# Refresh failures meaning the refresh token is unusable (wrong/broken 401101/401106-8, client
# or apiKey gone 401102/401104, revoked/reused/expired 401103). The server revokes the whole
# apiKey session on a reused refresh token, so retrying cannot help.
REFRESH_REAUTH_CODES = frozenset({401101, 401102, 401103, 401104, 401106, 401107, 401108})

# HTTP 409 on an order/FCO/batch request: the client/batch request id was already used.
HTTP_STATUS_CONFLICT = 409

# Smart OTP approval polling — max number of authenticate() attempts and the
# delay between them.
SMART_OTP_POLL_MAX_RETRIES = 5
SMART_OTP_POLL_INTERVAL_MS = 5_000

# Config defaults: poll every 5s for up to 60s in total.
DEFAULT_OTP_POLL_INTERVAL_MS = 5_000
DEFAULT_OTP_POLL_MAX_WAIT_MS = 60_000

# ---------------------------------------------------------------------------
# API Endpoints — Market Data
# ---------------------------------------------------------------------------
EP_DATA_OHLC = "/api/v3/data/ohlc"
EP_DATA_OHLC_DOWNLOAD = "/api/v3/data/ohlc/download"
EP_DATA_MASTER_DATA = "/api/v3/data/masterdata"
EP_DATA_INDEX_LIST = "/api/v3/data/indexList"
EP_DATA_INDEX_SUMMARY = "/api/v3/data/indexSummary"
EP_DATA_SECURITIES_BY_BOARD = "/api/v3/data/securitiesByBoard"
EP_DATA_SECURITIES_SUMMARY = "/api/v3/data/securitiesSummary"
EP_DATA_CORPORATE_ACTIONS = "/api/v3/data/corporateActions"

# corporateActions: the span of one request is capped at 5 days, pageSize must be one of these, language is vn or en.
CORPORATE_ACTIONS_MAX_DAYS = 5
CORPORATE_ACTIONS_PAGE_SIZES = (10, 20, 50, 100)
CORPORATE_ACTIONS_LANGUAGES = ("vn", "en")

# ---------------------------------------------------------------------------
# API Endpoints — Trading
# ---------------------------------------------------------------------------
EP_TRADING_ORDER = "/api/v3/trading/order"
EP_TRADING_ORDER_BATCH = "/api/v3/trading/order/batch"
EP_TRADING_MAX_BUY_SELL = "/api/v3/trading/maxBuySell"
EP_TRADING_FCO_ORDER = "/api/v3/trading/fco/order"
EP_TRADING_FCO_LIST = "/api/v3/trading/fco/list"
EP_TRADING_FCO_ORDER_BOOK = "/api/v3/trading/fco/orderbook"
EP_TRADING_FCO_STATUS_HISTORY = "/api/v3/trading/fco/statusHistory"

# ---------------------------------------------------------------------------
# API Endpoints — Portfolio & Account
# ---------------------------------------------------------------------------
EP_ACCOUNT_INFO = "/api/v3/account/info"
EP_ACCOUNT_BALANCE = "/api/v3/trading/accountBalance"
EP_ACCOUNT_PPMMR = "/api/v3/trading/ppmmrAccount"
EP_POSITIONS = "/api/v3/trading/position"
EP_ORDER_HISTORY = "/api/v3/trading/orderBook"

# ---------------------------------------------------------------------------
# WebSocket Constants
# ---------------------------------------------------------------------------
WS_THREAD_NAME = "SSIWebSocketThread"
WS_KEY_CHANNEL = "channel"

# Synthetic dispatch routes for frames that carry no ``channel``. Real channels (DATA,
# TRADING, HEARTBEAT) keep their own names as routes.
WS_ROUTE_ACK = "@ack"  # {"method", "channel", "status", "message"} replies to a request
WS_ROUTE_ERROR = "@error"  # {"code", "msg"} the server sends before closing a socket
WS_ROUTE_LIST_SUBSCRIPTION = "@list_subscription"  # {"trading": "a;b", "data": "x;y"}
WS_ROUTE_ID = "@id"  # frames answering a request that carried an ``id`` (trading socket)

# DATA-channel topic carrying market session flags (ATO, LO, ATC, ...) for all boards.
TOPIC_MARKET_FLAG = "market.flag"

# Order request ids: the server rejects anything longer than 20 characters.
MAX_CLIENT_REQUEST_ID_LENGTH = 20

# SDK default for the most orders in one batch request (20 is the SDK's own choice). The server's
# limit is MaxBatchOrderCount: its code default is 50 (OrderConfig.cs) and it is set per
# environment, so the production value is not confirmed. Set ``Config.max_batch_orders`` to match
# the server.
MAX_BATCH_ORDERS = 20

# ---------------------------------------------------------------------------
# WebSocket reconnect policy
# ---------------------------------------------------------------------------
WS_RECONNECT_MAX_DELAY_MS = 60_000  # upper bound of the exponential backoff
WS_RATE_LIMIT_BACKOFF_MS = 30_000  # minimum wait after the server answers 429 on connect
# Ceiling for the wait after a 429 refusal, even when the frame carries a larger retryAfter: keeps
# the value in range for asyncio.sleep / threading.Event.wait and stops the stream stalling too long.
WS_RATE_LIMIT_MAX_WAIT_MS = 180_000
WS_TOKEN_REFRESH_LEAD_MS = 60_000  # reconnect with a fresh token this long before expiry
# Longest single wait for that proactive reconnect (24 h). A refresh further away is waited for in
# 24 h steps, computing the remaining time again after each one (no reconnect, no new token), so a
# far-off or odd expiry never hands asyncio.sleep / threading.Event.wait an out-of-range timeout.
WS_TOKEN_REFRESH_MAX_WAIT_MS = 86_400_000
# Shortest time between two proactive token refreshes of one stream (30 s). When the expiry is still past
# or inside the lead right after a refresh (refresh token about to end, client clock ahead of the server),
# the next proactive refresh waits for the rest of this interval instead of refreshing and reconnecting in
# a tight loop. The first proactive refresh after connect() is not delayed; a normal expiry never is.
WS_TOKEN_REFRESH_MIN_INTERVAL_MS = 30_000
WS_SERVER_MAX_CONNECTIONS = 10  # the server allows this many sockets per client

# FastConnect.Stream does not enforce a frame size limit in its code. We still keep every frame we
# send under 4000 bytes as a precaution (a gateway or proxy in front may limit frames): a long
# topic list is split over several subscribe/unsubscribe frames.
WS_MAX_FRAME_BYTES = 4000

# Protocol-level ping of the SYNC stream client. ``websocket-client`` sends NO ping by default
# (``ping_interval=0``), so a half-open socket would never be noticed. The async client already
# gets ``websockets``' own default (ping every 20 s). FastConnect.Stream keepalive is 30 s, so
# the sync client pings every 20 s too. ``websocket-client`` rejects ``ping_timeout >=
# ping_interval``, so the pong deadline is shorter: 10 s.
WS_PING_INTERVAL_MS = 20_000
WS_PING_TIMEOUT_MS = 10_000
