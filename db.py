"""SQLite storage + the one-line-per-decision night.log."""
import json, sqlite3, time, datetime
import settings as S

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, sleeve TEXT, agent TEXT,
  symbol TEXT, decision TEXT, reason TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, ts REAL, sleeve TEXT, symbol TEXT,
  side TEXT, kind TEXT, req_usd REAL, req_qty REAL, status TEXT, reason TEXT, position_id INTEGER);
CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY, order_id INTEGER, ts REAL, symbol TEXT,
  side TEXT, qty REAL, price REAL, usd REAL, fee_usd REAL, slippage_pct REAL, ref_price REAL, source TEXT);
CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY, sleeve TEXT, symbol TEXT, mint TEXT,
  decimals INTEGER, side TEXT, qty REAL, orig_qty REAL, entry_price REAL, cost_usd REAL,
  stop_price REAL, tiers_hit INTEGER DEFAULT 0, peak_price REAL, last_mark REAL,
  opened_ts REAL, closed_ts REAL, status TEXT, realized_pnl REAL DEFAULT 0, funding_paid REAL DEFAULT 0,
  fees_paid REAL DEFAULT 0, close_reason TEXT);
CREATE TABLE IF NOT EXISTS feed_status(name TEXT PRIMARY KEY, last_ok_ts REAL, latency_ms REAL,
  last_error TEXT, last_error_ts REAL, fails INTEGER DEFAULT 0, ok_count INTEGER DEFAULT 0, err_count INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, pid INTEGER, version TEXT, started_ts REAL,
  last_heartbeat_ts REAL, heartbeats INTEGER DEFAULT 0, ended_ts REAL, end_reason TEXT);
CREATE TABLE IF NOT EXISTS gaps(id INTEGER PRIMARY KEY, start_ts REAL, end_ts REAL, duration_s REAL,
  reason TEXT, detected_by TEXT, created_ts REAL, UNIQUE(start_ts, end_ts));
"""

# v0.2 columns added to existing tables (idempotent migration; never drops data)
MIGRATIONS = {
    "positions": [("monitoring_gap_s", "REAL DEFAULT 0"), ("gap_count", "INTEGER DEFAULT 0"),
                  ("mark_ts", "REAL"), ("mark_source", "TEXT"), ("price_state", "TEXT"),
                  ("integrity_flags", "TEXT")],
    "feed_status": [("rate_limited_count", "INTEGER DEFAULT 0"), ("last_429_ts", "REAL"),
                    ("missing_count", "INTEGER DEFAULT 0")],
}


def migrate(con):
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def connect(path=None):
    con = sqlite3.connect(path or S.DB_PATH, isolation_level=None, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    migrate(con)
    return con


def now_local():
    return datetime.datetime.now().astimezone()


def log_decision(con, sleeve, agent, symbol, decision, reason, data=None, ts=None):
    """Every decision: one row in events + one line in night.log."""
    ts = time.time() if ts is None else ts
    con.execute("INSERT INTO events(ts,sleeve,agent,symbol,decision,reason,data) VALUES(?,?,?,?,?,?,?)",
                (ts, sleeve, agent, symbol, decision, reason, json.dumps(data or {}, default=str)))
    line = f"{datetime.datetime.fromtimestamp(ts).astimezone():%Y-%m-%d %H:%M:%S %Z} | {S.MODE} | {sleeve:<5} | {agent:<10} | {symbol:<10} | {decision:<8} | {reason}"
    with open(S.LOG_PATH, "a") as f:
        f.write(line + "\n")


def get_state(con, key, default=None):
    r = con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def set_state(con, key, value):
    con.execute("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def feed_ok(con, name, latency_ms):
    con.execute("""INSERT INTO feed_status(name,last_ok_ts,latency_ms,fails,ok_count) VALUES(?,?,?,0,1)
      ON CONFLICT(name) DO UPDATE SET last_ok_ts=excluded.last_ok_ts, latency_ms=excluded.latency_ms,
      fails=0, ok_count=ok_count+1""", (name, time.time(), latency_ms))


def feed_err(con, name, err, now=None):
    """Record a feed failure. HTTP 429 / rate-limited bodies are counted separately; an in-backoff
    skip is recorded as a rate-limit consequence, not a fresh request error."""
    now = time.time() if now is None else now
    e = str(err)[:200]
    is_429 = "429" in e or "rate-limited" in e
    is_missing = "empty" in e or "missing" in e
    con.execute("""INSERT INTO feed_status(name,last_error,last_error_ts,fails,err_count,rate_limited_count,last_429_ts,missing_count)
      VALUES(?,?,?,1,1,?,?,?)
      ON CONFLICT(name) DO UPDATE SET last_error=excluded.last_error, last_error_ts=excluded.last_error_ts,
      fails=fails+1, err_count=err_count+1, rate_limited_count=rate_limited_count+excluded.rate_limited_count,
      last_429_ts=COALESCE(excluded.last_429_ts, last_429_ts), missing_count=missing_count+excluded.missing_count""",
                (name, e, now, 1 if is_429 else 0, now if is_429 else None, 1 if is_missing else 0))
