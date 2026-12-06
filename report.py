"""Shared, read-only reporting (v0.2) used by status.py and make_dashboard_data.py.

Separates: realized P&L (closed trades + realized costs on open positions), unrealized P&L (only at
reliable marks), equity, open positions, closed trades, win/loss (n/a with zero closed), data-quality
warnings, and monitoring uptime/downtime. Unknown stays None ("unknown"); nothing is estimated.
"""
import json, os, time, datetime
import settings as S
import db, monitor, health, integrity


def et(ts, fmt="%b %-d, %-I:%M %p %Z"):
    return datetime.datetime.fromtimestamp(ts).astimezone().strftime(fmt) if ts else "unknown"


def process_state(base="."):
    pidf = os.path.join(base, "kai-desk.pid")
    pid = open(pidf).read().strip() if os.path.exists(pidf) else None
    return pid, bool(pid) and os.path.exists(f"/proc/{pid}")


def snapshot(con, now=None, base="."):
    now = time.time() if now is None else now
    pid, running = process_state(base)
    hb = db.get_state(con, "heartbeat")
    hb_age = (now - hb["wall"]) if hb else None
    alive = running and hb_age is not None and hb_age <= S.GAP_THRESHOLD_SEC
    cash = db.get_state(con, "cash")
    rs = db.get_state(con, "risk") or {}
    eq_state = db.get_state(con, "equity") or {}
    cols = {r[1] for r in con.execute("PRAGMA table_info(positions)")}
    pos = [dict(r) for r in con.execute("SELECT * FROM positions ORDER BY id")]
    for p in pos:
        for c in ("monitoring_gap_s", "gap_count", "mark_ts", "price_state", "integrity_flags"):
            p.setdefault(c, None)

    opens, closed = [p for p in pos if p["status"] == "open"], [p for p in pos if p["status"] == "closed"]
    open_rows, unreal, unreliable = [], 0.0, []
    for p in opens:
        d = 1 if p["side"] == "long" else -1
        ok, why = health.mark_reliable(p, now, bot_alive=alive)
        u = d * (p["last_mark"] - p["entry_price"]) * p["qty"] if ok else None
        if ok:
            unreal += u
        else:
            unreliable.append(f"{p['symbol']} ({why})")
        open_rows.append({
            "id": p["id"], "sleeve": p["sleeve"], "symbol": p["symbol"], "side": p["side"], "qty": p["qty"],
            "entry": p["entry_price"], "stop": p["stop_price"], "opened_et": et(p["opened_ts"]),
            "mark": p["last_mark"] if ok else None, "mark_reliable": ok, "mark_note": why,
            "last_mark_seen": p["last_mark"], "last_mark_et": et(p["mark_ts"]),
            "unrealized_pnl_usd": u, "pnl_usd": u,
            "pnl_pct": (d * (p["last_mark"] / p["entry_price"] - 1)) if ok else None,
            "realized_so_far_usd": p["realized_pnl"], "fees_paid_usd": p["fees_paid"], "funding_paid_usd": p["funding_paid"],
            "monitoring_gap_min": round((p["monitoring_gap_s"] or 0) / 60, 1), "gap_count": p["gap_count"] or 0,
            "flags": json.loads(p["integrity_flags"] or "[]"),
        })
    realized_closed = sum(p["realized_pnl"] or 0 for p in closed)
    realized_open = sum(p["realized_pnl"] or 0 for p in opens)
    unreal_val = unreal if not unreliable else None
    equity = (S.STARTING_EQUITY_USD + realized_closed + realized_open + unreal) if unreal_val is not None else None
    wins = sum(1 for p in closed if (p["realized_pnl"] or 0) > 0)
    losses = len(closed) - wins

    feeds = []
    for f in con.execute("SELECT * FROM feed_status ORDER BY name"):
        f = dict(f)
        for c in ("rate_limited_count", "last_429_ts", "missing_count"):
            f.setdefault(c, None)
        state, detail = health.classify_feed(f, now)
        feeds.append({"name": f["name"], "state": state, "detail": detail,
                      "last_ok_age_s": round(now - f["last_ok_ts"]) if f["last_ok_ts"] else None,
                      "latency_ms": f["latency_ms"], "ok": f["ok_count"], "err": f["err_count"],
                      "rate_limited": f["rate_limited_count"] or 0, "missing": f["missing_count"] or 0,
                      "last_error": f["last_error"]})

    up = monitor.uptime(con, now)
    gaps = [{"start_et": et(r["start_ts"], "%m-%d %-I:%M:%S %p %Z"), "end_et": et(r["end_ts"], "%m-%d %-I:%M:%S %p %Z"),
             "duration_min": round(r["duration_s"] / 60, 1), "reason": r["reason"], "detected_by": r["detected_by"]}
            for r in con.execute("SELECT * FROM gaps ORDER BY start_ts")]
    issues = integrity.check(con, now, cash=cash)

    warnings = []
    if not running:
        warnings.append("bot process is not running")
    elif not alive:
        warnings.append(f"no heartbeat for {hb_age:.0f}s" if hb_age is not None else "no heartbeat recorded yet (pre-v0.2 process?)")
    if up["ongoing_gap_s"]:
        warnings.append(f"currently unmonitored for {up['ongoing_gap_s'] / 60:.0f} min")
    for f in feeds:
        if f["name"] in S.CORE_FEEDS and f["state"] != "OK":
            warnings.append(f"core feed {f['name']} {f['state']}: {f['detail']}")
    for u in unreliable:
        warnings.append(f"no reliable price for {u}")
    for i in issues:
        warnings.append(f"integrity {i['level']}: #{i['position_id']} {i['code']} - {i['msg']}")
    if any(p["monitoring_gap_s"] for p in opens):
        warnings.append("funding during monitoring gaps was not accrued (unknown); stops were not watched during gaps")

    if not alive:
        bot_state = "DOWN"
    elif unreliable or any(f["name"] in S.CORE_FEEDS and f["state"] != "OK" for f in feeds) or \
            any(i["level"] == "error" for i in issues):
        bot_state = "DEGRADED"
    else:
        bot_state = "OK"
    state_label = bot_state if bot_state == "OK" else f"{bot_state}: " + "; ".join(warnings[:3])

    return {
        "version": S.VERSION, "mode": S.MODE, "snapshot_ts": now, "snapshot_et": et(now),
        "running": running, "pid": pid, "heartbeat_age_s": round(hb_age) if hb_age is not None else None,
        "bot_state": bot_state, "bot_state_label": state_label,
        "start": S.STARTING_EQUITY_USD, "cash": cash,
        "equity": equity, "equity_reliable": equity is not None,
        "equity_note": None if equity is not None else "unknown: " + "; ".join(unreliable or ["bot not heartbeating"]),
        "last_reliable_equity": eq_state.get("equity"),
        "last_reliable_equity_et": et(eq_state.get("ts")),
        "realized_pnl_usd": realized_closed + realized_open,
        "realized_closed_trades_usd": realized_closed,
        "realized_on_open_positions_usd": realized_open,
        "unrealized_pnl_usd": unreal_val,
        "open_positions": open_rows, "open_count": len(open_rows),
        "closed_trades": len(closed), "wins": wins, "losses": losses,
        "win_rate": (wins / len(closed)) if closed else None,
        "kill_switch": rs.get("kill_switch"), "loss_streak": rs.get("loss_streak"),
        "paused": (rs.get("pause_until") or 0) > now, "day_start": rs.get("day_start_equity"),
        "feeds": feeds, "uptime": up, "gaps": gaps, "integrity_issues": issues, "warnings": warnings,
    }
