"""Kai Desk settings. Every tunable number lives here.

MODE is PAPER. There is no live code path in this version: nothing signs,
sends or swaps. Going live requires new code AND Mario's explicit go-live.
"""

MODE = "PAPER"
VERSION = "0.2.0"

# ---- account ----
STARTING_EQUITY_USD = 250.0

# ---- risk (Grok Desk defaults) ----
MAX_PER_TRADE_PCT = 0.35          # max 35% of equity in one position
MAX_OPEN_POSITIONS = 3
STOP_LOSS_PCT = -0.05             # -5% on price, every position, no exceptions
TAKE_PROFIT_TIERS = [0.25, 0.60, 1.20]   # +25/+60/+120% on price
TAKE_PROFIT_SELL_FRACTION = 1 / 3        # sell a third of ORIGINAL size at each tier
MOVE_STOP_TO_ENTRY_AFTER_TIER = 1
TRAIL_PCT_AFTER_TP1 = 0.15        # after tier 1, trail stop 15% below peak (above trough for shorts)
MAX_SLIPPAGE_PCT = 0.02           # reject any fill estimated worse than 2%
DAILY_LOSS_LIMIT_PCT = -0.15      # -15% vs day-start equity -> kill switch (flatten + halt)
LOSS_STREAK_PAUSE = 3             # 3 losing trades in a row ...
LOSS_STREAK_PAUSE_MIN = 30        # ... -> 30 minute pause on new entries
MIN_TRADE_USD = 5.0

# ---- perps sleeve (Hyperliquid public data, paper fills) ----
PERPS_COINS = ["SOL", "ETH", "BTC"]
PERPS_LEVERAGE = 1                # constant 1x for now
PERPS_TAKER_FEE = 0.00045         # Hyperliquid base-tier taker fee 0.045% per side
PERPS_POLL_SEC = 10
PERPS_CANDLE_POLL_SEC = 60
PERPS_CTX_POLL_SEC = 30           # funding/mark context (heavier call) every 30s
PERPS_MAX_CTX_AGE_SEC = 90
PERPS_MAX_BOOK_AGE_SEC = 15       # older book = stale = skip
PERPS_SNIFF_MOVE_PCT = 0.0030     # |5m return| >= 0.30% flags a candidate
PERPS_SNIFF_VOL_X = 3.0           # last 1m volume >= 3x 30m average flags a candidate
PERPS_MAX_SPREAD_BPS = 5.0
PERPS_MIN_DEPTH_X = 10.0          # depth within 0.5% of mid on our side >= 10x order size
PERPS_MAX_ABS_FUNDING_HR = 0.0005 # |hourly funding| above 0.05%/h = reject
PERPS_FUNDING_OK_HR = 0.00003     # vote: we're not paying more than 0.003%/h
PERPS_MIN_VOTES = 4               # of 5 checks must agree
PERPS_MIN_EDGE_BPS = 5.0          # heuristic edge after fees/spread/slippage
PERPS_COOLDOWN_MIN = 15           # per coin, after a decision to trade or a close

# ---- memes sleeve (new Solana tokens; Jupiter + DexScreener + Solana RPC) ----
MEME_POLL_SEC = 60
MEME_EXIT_POLL_SEC = 20
MEME_MAX_DATA_AGE_SEC = 120
MEME_MAX_AGE_HOURS = 72           # "new" = first pool younger than 72h
MEME_MIN_AGE_MIN = 10             # ignore pools younger than 10 min
MEME_LIQUIDITY_FLOOR_USD = 25000
MEME_MAX_TOP_HOLDERS_PCT = 35.0   # top-holder share above this = reject; unknown = reject
MEME_MAX_DEV_BALANCE_PCT = 5.0
MEME_SNIFF_MIN_VOL5M_USD = 5000
MEME_SNIFF_VOL_SPIKE_X = 2.0      # 5m volume >= 2x the 1h per-5m average
MEME_GATE_THRESHOLD = 0.72
MEME_NETWORK_FEE_USD = 0.01       # ASSUMPTION: Solana base+priority fee per swap; tune when live
MEME_COOLDOWN_MIN = 60            # don't re-evaluate the same token for 60 min after a decision
MEME_CACHE_SEC = 600              # reuse last-good Jupiter lists across 429s
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
WSOL_MINT = "So11111111111111111111111111111111111111112"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"

# ---- feeds ----
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
JUP_BASE = "https://lite-api.jup.ag"
DEXSCREENER_BASE = "https://api.dexscreener.com"
GECKO_BASE = "https://api.geckoterminal.com/api/v2"
SOLANA_RPC_URL = "https://api.mainnet-beta.solana.com"
HTTP_TIMEOUT_SEC = 8
MIN_INTERVAL_SEC = {              # per-host politeness (shared IP; Jupiter lite is strict)
    "api.hyperliquid.xyz": 0.3,
    "lite-api.jup.ag": 8.0,
    "api.dexscreener.com": 1.0,
    "api.geckoterminal.com": 2.0,
    "api.mainnet-beta.solana.com": 1.5,
}
MAX_BACKOFF_SEC = 30              # shared egress IP gets intermittent 429s; back off, then retry

# ---- monitoring / data quality (v0.2) ----
HEARTBEAT_SEC = 10                # monitor loop writes a heartbeat this often
GAP_THRESHOLD_SEC = 30            # wall-clock jump > 3x heartbeat = monitoring gap
CLOCK_DIVERGENCE_SEC = 5          # wall vs monotonic disagreement => sleep/suspend or clock jump
RECON_GAP_SEC = 150               # pre-v0.2 history: >150s with no log line (perps scan is 60s) = gap
MARK_MAX_AGE_SEC = 60             # a position mark older than this is not a reliable price
POST_GAP_ENTRY_WINDOW_SEC = 600   # flag positions opened within 10 min after a gap
FEED_STALE_SEC = {                # continuous feeds: no good update for this long = STALE
    "hl.ws.book": 15, "hl.ws.ctx": 90, "gecko.pools": 300, "jup.tokens": 300,
}
ON_DEMAND_FEEDS = ["hl.candles", "hl.book", "hl.meta", "dexscreener", "solana.rpc", "jup.quote", "hl.ws"]
CORE_FEEDS = ["hl.ws.book", "hl.ws.ctx"]

# ---- files ----
DB_PATH = "db.sqlite"
LOG_PATH = "night.log"
STATUS_EVERY_SEC = 60
