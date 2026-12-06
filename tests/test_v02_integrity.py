"""v0.2 reliability / integrity tests. All run against a temp db (see conftest.tmpdesk)."""
import asyncio, json, time
import pytest
import settings as S
import db, monitor, health, integrity, report, sniffer, feeds, risk


class Clock:
    def __init__(self, wall=1_795_800_000.0, mono=1000.0):
        self.w, self.m = wall, mono
    def wall(self): return self.w
    def mono(self): return self.m
    def advance(self, wall, mono=None):
        self.w += wall
        self.m += wall if mono is None else mono


def open_position(con, symbol="ETH", side="short", entry=1649.6, qty=0.0530416, ts=None, fee=0.039, sleeve="PERPS"):
    """Insert a position exactly the way Desk.try_open books one (position + order + fill)."""
    ts = ts or time.time()
    stop = risk.stop_price_for(entry, side)
    cur = con.execute(
        "INSERT INTO positions(sleeve,symbol,side,qty,orig_qty,entry_price,cost_usd,stop_price,peak_price,last_mark,"
        "opened_ts,status,realized_pnl,fees_paid,mark_ts,price_state,integrity_flags) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sleeve, symbol, side, qty, qty, entry, entry * qty, stop, entry, entry, ts, "open", -fee, fee, ts, "OK", "[]"))
    pid = cur.lastrowid
    oid = con.execute("INSERT INTO orders(ts,sleeve,symbol,side,kind,req_usd,req_qty,status,reason,position_id)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?)", (ts, sleeve, symbol, side, "entry", entry * qty, qty, "filled", "t", pid)).lastrowid
    con.execute("INSERT INTO fills(order_id,ts,symbol,side,qty,price,usd,fee_usd,slippage_pct,ref_price,source)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)", (oid, ts, symbol, "sell", qty, entry, entry * qty, fee, 0, entry, "test"))
    return pid


# ---------- 1. sleep / wake ----------
def test_sleep_wake_detected_as_gap(tmpdesk):
    con, c = db.connect(), Clock()
    m = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1)
    assert m.start() is None
    c.advance(10); assert m.tick() is None                    # normal heartbeat
    c.advance(8 * 3600, mono=5)                               # suspend: wall jumps, monotonic doesn't
    g = m.tick()
    assert g and abs(g["duration_s"] - 8 * 3600) < 1 and "sleep/suspend" in g["reason"]
    row = con.execute("SELECT * FROM gaps").fetchone()
    assert row["detected_by"] == "heartbeat" and row["duration_s"] > 28000


def test_vm_freeze_vs_sleep_reason(tmpdesk):
    con, c = db.connect(), Clock()
    m = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1)
    m.start()
    c.advance(600)                                            # both clocks moved: frozen process / VM pause
    g = m.tick()
    assert g and "stalled or VM paused" in g["reason"]


def test_gap_never_counted_as_uptime(tmpdesk):
    con, c = db.connect(), Clock()
    m = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1)
    m.start()
    for _ in range(6):                                        # 60s monitored
        c.advance(10); m.tick()
    c.advance(3600, mono=1); m.tick()                         # 1h asleep
    for _ in range(6):
        c.advance(10); m.tick()
    u = monitor.uptime(con, c.wall())
    assert abs(u["downtime_s"] - 3600) < 1
    assert u["uptime_pct"] < 4                                # ~120s of 3720s


def test_ongoing_gap_when_process_silent(tmpdesk):
    con, c = db.connect(), Clock()
    m = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1)
    m.start()
    u = monitor.uptime(con, c.wall() + 900)                   # nobody ticked for 15 min
    assert u["ongoing_gap_s"] >= 899 and u["downtime_s"] >= 899


# ---------- 2. restart / recovery ----------
def test_restart_unclean_then_graceful(tmpdesk):
    con, c = db.connect(), Clock()
    m1 = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1); m1.start()
    c.advance(10); m1.tick()
    c.advance(300)                                            # crashed (no stop()), restarted 5 min later
    m2 = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=2)
    g = m2.start()
    assert g and "without a shutdown record" in g["reason"]
    assert "unclean" in con.execute("SELECT end_reason FROM runs WHERE pid=1").fetchone()[0]
    m2.stop("graceful (SIGTERM)")
    c.advance(120)
    g3 = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=3).start()
    assert g3 and "graceful (SIGTERM)" in g3["reason"]


def test_positions_and_cash_reload_after_restart(tmpdesk):
    import main
    d1 = main.Desk()
    fill = {"qty": 0.05, "price": 1600.0, "ref": 1600.1, "usd": 80.0, "fee": 0.036, "slip": 0.0001, "source": "test book"}
    pid = d1.try_open("PERPS", "ETH", "short", fill, why="test")
    assert pid
    cash1 = d1.cash
    d1.con.close()
    d2 = main.Desk()                                          # fresh process, same db
    ps = d2.open_positions()
    assert len(ps) == 1 and ps[0]["id"] == pid and ps[0]["qty"] == 0.05 and ps[0]["entry_price"] == 1600.0
    assert ps[0]["stop_price"] == pytest.approx(1680.0)
    assert d2.cash == pytest.approx(cash1) == pytest.approx(250 - 80 - 0.036)
    assert [i for i in integrity.check(d2.con, cash=d2.cash) if i["level"] == "error"] == []


def test_reconstruct_pre_v02_gaps_from_events(tmpdesk):
    con = db.connect()
    t0 = 1_795_800_000.0
    for t in (t0, t0 + 60, t0 + 120, t0 + 120 + 7 * 3600, t0 + 120 + 7 * 3600 + 60):
        db.log_decision(con, "PERPS", "sniffer", "SOL", "SCAN", "x", ts=t)
    gaps = monitor.Monitor(con).reconstruct()
    assert len(gaps) == 1 and abs(gaps[0]["duration_s"] - 7 * 3600) < 1
    assert monitor.Monitor(con).reconstruct() == []           # idempotent


# ---------- 3. stale feeds / rate limits ----------
def test_stale_core_feed_classified(tmpdesk):
    now = 1_795_800_000.0
    row = {"name": "hl.ws.book", "last_ok_ts": now - 120, "last_error_ts": None, "last_429_ts": None}
    assert health.classify_feed(row, now)[0] == "STALE"
    row["last_ok_ts"] = now - 3
    assert health.classify_feed(row, now)[0] == "OK"
    assert health.classify_feed({"name": "hl.ws.book", "last_ok_ts": None, "last_error_ts": None, "last_429_ts": None}, now)[0] == "MISSING"


def test_rate_limit_429_counted_and_backed_off(tmpdesk):
    con = db.connect()

    class Resp:
        status = 429
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self, content_type=None): return None

    class Sess:
        def request(self, *a, **k): return Resp()

    h = feeds.Http(con); h.session = Sess()
    assert asyncio.run(h.request("jup.tokens", "GET", "https://lite-api.jup.ag/x")) is None
    r = dict(con.execute("SELECT * FROM feed_status WHERE name='jup.tokens'").fetchone())
    assert r["rate_limited_count"] == 1 and r["last_429_ts"] and r["last_ok_ts"] is None
    assert h.next_ok["lite-api.jup.ag"] > time.time()          # backoff set
    assert health.classify_feed(r)[0] == "RATE_LIMITED"


def test_stale_mark_not_used_for_pnl_or_equity(tmpdesk):
    con = db.connect()
    now = time.time()
    pid = open_position(con, ts=now - 3600)
    con.execute("UPDATE positions SET last_mark=1600, mark_ts=? WHERE id=?", (now - 3000, pid))   # 50 min old mark
    db.set_state(con, "cash", 250 - 1649.6 * 0.0530416 - 0.039)
    db.set_state(con, "heartbeat", {"wall": now, "pid": 1, "run_id": 1})
    r = report.snapshot(con, now)
    p = r["open_positions"][0]
    assert p["mark_reliable"] is False and p["unrealized_pnl_usd"] is None and p["mark"] is None
    assert r["equity"] is None and r["unrealized_pnl_usd"] is None
    assert any("no reliable price for ETH" in w for w in r["warnings"])


def test_unreliable_price_blocks_exit_evaluation(tmpdesk):
    import main
    d = main.Desk()
    pid = open_position(d.con, entry=100.0, qty=1.0, side="long")
    d.books["ETH"] = {"bids": [(90.0, 10)], "asks": [(90.1, 10)], "ts": time.time() - 3600}   # stale; would hit stop
    asyncio.run(d.perps_exits())
    p = d.open_positions()[0]
    assert p["status"] == "open" and p["price_state"] == "UNRELIABLE"   # no action on bad data
    assert d.con.execute("SELECT COUNT(*) FROM orders WHERE kind!='entry'").fetchone()[0] == 0


def test_entry_blocked_when_equity_unknown(tmpdesk):
    import main
    d = main.Desk()
    pid = open_position(d.con)
    d.con.execute("UPDATE positions SET price_state='UNRELIABLE' WHERE id=?", (pid,))
    fill = {"qty": 1, "price": 70.0, "ref": 70.0, "usd": 70.0, "fee": 0.03, "slip": 0.0, "source": "t"}
    assert d.try_open("PERPS", "SOL", "long", fill) is None
    assert "DEGRADED" in d.con.execute("SELECT reason FROM orders ORDER BY id DESC LIMIT 1").fetchone()[0]


# ---------- 4. missing historical data ----------
def _candles(minutes, start=1_795_800_000_000):
    return [{"t": start + 60000 * i, "c": 100.0 + i, "v": 1.0} for i in minutes]


def test_history_not_ready_and_holes():
    now = (1_795_800_000_000 + 60000 * 7) / 1000
    assert "history not ready" in sniffer.history_issue(_candles(range(3)), now)
    assert sniffer.history_issue(_candles(range(7)), now) is None
    assert sniffer.perps_metrics(_candles(range(7)), 107.0, now) is not None


def test_sleep_spanning_history_rejected():
    """The 07:29 Nov 28 bug: 5 pre-sleep candles + 2 post-wake candles must not make a '5m move'."""
    pre = _candles(range(5))
    post = _candles(range(480, 482))                           # 8 hours later
    now = (post[-1]["t"] + 30000) / 1000
    issue = sniffer.history_issue(pre + post, now)
    assert issue and "hole" in issue
    assert sniffer.perps_metrics(pre + post, 99.0, now) is None
    assert "stale" in sniffer.history_issue(_candles(range(7)), (1_795_800_000_000 + 60000 * 30) / 1000)


# ---------- 5. open positions during downtime ----------
def test_open_position_flagged_for_gap(tmpdesk):
    con, c = db.connect(), Clock(wall=time.time())
    m = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1); m.start()
    pid = open_position(con, ts=c.wall())
    closed_before = open_position(con, symbol="BTC", ts=c.wall() - 7200)
    con.execute("UPDATE positions SET status='closed', closed_ts=?, qty=0 WHERE id=?", (c.wall() - 3600, closed_before))
    c.advance(10); m.tick()
    c.advance(1800, mono=2); m.tick()                          # 30 min asleep while ETH open
    p = dict(con.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone())
    assert abs(p["monitoring_gap_s"] - 1800) < 1 and p["gap_count"] == 1
    assert "monitoring_gap" in json.loads(p["integrity_flags"])
    assert con.execute("SELECT monitoring_gap_s FROM positions WHERE id=?", (closed_before,)).fetchone()[0] == 0
    assert any(i["code"] == "history_gap" for i in integrity.check(con))


def test_entry_right_after_gap_flagged(tmpdesk):
    con, c = db.connect(), Clock(wall=time.time())
    m = monitor.Monitor(con, wall=c.wall, mono=c.mono, pid=1); m.start()
    c.advance(7200, mono=1); m.tick()                          # wake
    pid = open_position(con, ts=c.wall() + 5)                 # opened 5s after waking
    m.recompute_position_gaps()
    flags = json.loads(con.execute("SELECT integrity_flags FROM positions WHERE id=?", (pid,)).fetchone()[0])
    assert "entry_signal_window_spanned_gap" in flags


# ---------- 6. P&L / duplicates / corrupted records ----------
def test_clean_books_pass(tmpdesk):
    con = db.connect()
    open_position(con)
    cash = 250 - 1649.6 * 0.0530416 - 0.039
    assert [i for i in integrity.check(con, cash=cash) if i["level"] == "error"] == []


def test_incorrect_pnl_detected(tmpdesk):
    con = db.connect()
    pid = open_position(con)
    con.execute("UPDATE positions SET realized_pnl=5.0 WHERE id=?", (pid,))   # nonsense profit
    codes = {i["code"] for i in integrity.check(con)}
    assert "pnl" in codes


def test_cash_mismatch_detected(tmpdesk):
    con = db.connect()
    open_position(con)
    assert any(i["code"] == "cash" for i in integrity.check(con, cash=250.0))


def test_duplicate_entries_detected(tmpdesk):
    con = db.connect()
    ts = time.time()
    open_position(con, ts=ts)
    open_position(con, ts=ts)
    codes = [i["code"] for i in integrity.check(con)]
    assert codes.count("duplicate") >= 1


def test_duplicate_fill_detected(tmpdesk):
    con = db.connect()
    open_position(con)
    con.execute("INSERT INTO fills(order_id,ts,symbol,side,qty,price,usd,fee_usd,slippage_pct,ref_price,source)"
                " SELECT order_id,ts,symbol,side,qty,price,usd,fee_usd,slippage_pct,ref_price,source FROM fills WHERE id=1")
    assert any(i["code"] == "fill_count" for i in integrity.check(con))


def test_incomplete_and_corrupted_records(tmpdesk):
    con = db.connect()
    a = open_position(con, symbol="ETH")
    b = open_position(con, symbol="BTC", entry=59243, qty=0.0014767)
    c_ = open_position(con, symbol="SOL", entry=70, qty=1.0)
    con.execute("UPDATE positions SET entry_price=NULL WHERE id=?", (a,))
    con.execute("UPDATE positions SET qty=orig_qty*2 WHERE id=?", (b,))
    con.execute("UPDATE positions SET status='closed' WHERE id=?", (c_,))          # closed but no closed_ts, qty left
    con.execute("INSERT INTO fills(order_id,ts,symbol,side,qty,price,usd,fee_usd,slippage_pct,ref_price,source)"
                " VALUES(999,0,'X','buy',1,1,1,0,0,1,'t')")                     # orphan
    issues = integrity.check(con)
    by = {(i["position_id"], i["code"]) for i in issues}
    assert (a, "incomplete") in by and (b, "size") in by and (c_, "status") in by
    assert any(i["code"] == "orphan_fill" for i in issues)
    r = report.snapshot(con)                                   # reporting must not crash on bad rows
    assert r["bot_state"] in ("DOWN", "DEGRADED")


def test_realized_and_unrealized_separated(tmpdesk):
    con = db.connect()
    now = time.time()
    pid = open_position(con, entry=100.0, qty=1.0, side="long", fee=0.05, ts=now - 100)
    con.execute("UPDATE positions SET last_mark=110, mark_ts=? WHERE id=?", (now - 5, pid))
    db.set_state(con, "cash", 250 - 100 - 0.05)
    db.set_state(con, "heartbeat", {"wall": now, "pid": 1, "run_id": 1})
    import os
    open("kai-desk.pid", "w").write(str(os.getpid()))         # this test process counts as "running"
    r = report.snapshot(con, now)
    assert r["unrealized_pnl_usd"] == pytest.approx(10.0)
    assert r["realized_pnl_usd"] == pytest.approx(-0.05) and r["realized_closed_trades_usd"] == 0
    assert r["equity"] == pytest.approx(250 - 0.05 + 10.0)
    assert r["closed_trades"] == 0 and r["win_rate"] is None
