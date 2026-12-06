"""Position-integrity checker (v0.2). Reads only; returns a list of issues. Never repairs or invents."""
import json, time
import settings as S
import risk

TOL_USD = 0.005


def _issue(level, pid, code, msg):
    return {"level": level, "position_id": pid, "code": code, "msg": msg}


def check(con, now=None, cash=None):
    now = time.time() if now is None else now
    issues = []
    pos = [dict(r) for r in con.execute("SELECT * FROM positions ORDER BY id")]
    orders = [dict(r) for r in con.execute("SELECT * FROM orders ORDER BY id")]
    fills = [dict(r) for r in con.execute("SELECT * FROM fills ORDER BY id")]
    order_ids = {o["id"] for o in orders}
    pos_ids = {p["id"] for p in pos}
    fills_by_order = {}
    for f in fills:
        fills_by_order.setdefault(f["order_id"], []).append(f)
        if f["order_id"] not in order_ids:
            issues.append(_issue("error", None, "orphan_fill", f"fill {f['id']} points at missing order {f['order_id']}"))
    for o in orders:
        if o["status"] == "filled" and o["position_id"] not in pos_ids:
            issues.append(_issue("error", o["position_id"], "orphan_order", f"filled order {o['id']} has no position"))
        if o["status"] == "filled" and len(fills_by_order.get(o["id"], [])) != 1:
            issues.append(_issue("error", o["position_id"], "fill_count",
                                 f"order {o['id']} has {len(fills_by_order.get(o['id'], []))} fills (expected 1)"))

    open_keys = {}
    for p in pos:
        pid = p["id"]
        req = {k: p.get(k) for k in ("sleeve", "symbol", "side", "qty", "orig_qty", "entry_price", "opened_ts", "status")}
        missing = [k for k, v in req.items() if v is None]
        if missing:
            issues.append(_issue("error", pid, "incomplete", f"missing fields: {', '.join(missing)}"))
            continue
        if p["side"] not in ("long", "short") or p["status"] not in ("open", "closed"):
            issues.append(_issue("error", pid, "corrupt", f"bad side/status {p['side']}/{p['status']}"))
            continue
        if p["entry_price"] <= 0 or p["orig_qty"] <= 0:
            issues.append(_issue("error", pid, "corrupt", "non-positive entry price or size"))
            continue
        if p["qty"] < -1e-12 or p["qty"] > p["orig_qty"] * (1 + 1e-9):
            issues.append(_issue("error", pid, "size", f"qty {p['qty']} outside 0..orig_qty {p['orig_qty']}"))
        if p["opened_ts"] > now + 60 or p["opened_ts"] < 1.6e9:
            issues.append(_issue("error", pid, "timestamp", "opened_ts implausible"))
        if p["status"] == "open":
            if p["closed_ts"] is not None:
                issues.append(_issue("error", pid, "status", "open position has closed_ts"))
            key = (p["sleeve"], p["symbol"], p["mint"])
            if key in open_keys:
                issues.append(_issue("error", pid, "duplicate", f"second open position for {p['symbol']} (also #{open_keys[key]})"))
            open_keys[key] = pid
            if p["stop_price"] is None:
                issues.append(_issue("error", pid, "no_stop", "open position has no stop"))
            elif (p["tiers_hit"] or 0) == 0 and abs(p["stop_price"] - risk.stop_price_for(p["entry_price"], p["side"])) > 1e-6 * p["entry_price"]:
                issues.append(_issue("warn", pid, "stop_mismatch", f"stop {p['stop_price']} != rule stop for entry"))
        else:
            if p["closed_ts"] is None or p["closed_ts"] < p["opened_ts"]:
                issues.append(_issue("error", pid, "status", "closed position missing/invalid closed_ts"))
            if abs(p["qty"]) > 1e-12:
                issues.append(_issue("error", pid, "status", "closed position still has qty"))
        if p["cost_usd"] is not None and abs(p["cost_usd"] - p["entry_price"] * p["orig_qty"]) > max(TOL_USD, 0.005 * p["cost_usd"]):
            issues.append(_issue("error", pid, "cost", "cost_usd != entry_price x orig_qty"))
        # same symbol, same open timestamp = double insert
        dups = [q for q in pos if q["id"] != pid and q["symbol"] == p["symbol"] and q["opened_ts"] == p["opened_ts"]]
        if dups and pid < dups[0]["id"]:
            issues.append(_issue("error", pid, "duplicate", f"positions #{pid} and #{dups[0]['id']} have identical open time"))

        # entry order + fill must match the position; fees and P&L must recompute
        p_orders = [o for o in orders if o["position_id"] == pid and o["status"] == "filled"]
        entry = [o for o in p_orders if o["kind"] == "entry"]
        if len(entry) != 1:
            issues.append(_issue("error", pid, "entry_order", f"{len(entry)} filled entry orders (expected 1)"))
            continue
        ef = fills_by_order.get(entry[0]["id"], [])
        if len(ef) != 1:
            continue
        ef = ef[0]
        if abs(ef["price"] - p["entry_price"]) > 1e-9 * p["entry_price"] or abs(ef["qty"] - p["orig_qty"]) > 1e-9 * p["orig_qty"]:
            issues.append(_issue("error", pid, "entry_fill", "entry fill price/qty differs from position"))
        d = 1 if p["side"] == "long" else -1
        all_fills = [f for o in p_orders for f in fills_by_order.get(o["id"], [])]
        fee_sum = sum(f["fee_usd"] or 0 for f in all_fills)
        if abs(fee_sum - (p["fees_paid"] or 0)) > TOL_USD:
            issues.append(_issue("error", pid, "fees", f"fees_paid {p['fees_paid']} != sum of fill fees {fee_sum:.6f}"))
        exit_fills = [f for o in p_orders if o["kind"] in ("exit", "partial") for f in fills_by_order.get(o["id"], [])]
        sold = sum(f["qty"] for f in exit_fills)
        if abs((p["orig_qty"] - sold) - (p["qty"] if p["status"] == "open" else 0)) > 1e-9 * p["orig_qty"] + 1e-12:
            issues.append(_issue("error", pid, "size", f"orig {p['orig_qty']} - exits {sold} != qty {p['qty']}"))
        expect = sum(d * (f["price"] - p["entry_price"]) * f["qty"] for f in exit_fills) - fee_sum - (p["funding_paid"] or 0)
        if abs(expect - (p["realized_pnl"] or 0)) > TOL_USD:
            issues.append(_issue("error", pid, "pnl", f"realized_pnl {p['realized_pnl']:.6f} != recomputed {expect:.6f}"))
        if (p.get("monitoring_gap_s") or 0) > 0:
            issues.append(_issue("warn", pid, "history_gap",
                                 f"unmonitored for {p['monitoring_gap_s'] / 60:.0f} min while open; prices/stops in that window unknown"))
        for flag in json.loads(p.get("integrity_flags") or "[]"):
            if flag == "entry_signal_window_spanned_gap":
                issues.append(_issue("warn", pid, "signal_gap", "opened within 10 min after a gap: entry signal history may span the gap"))

    if cash is not None:
        realized = sum(p["realized_pnl"] or 0 for p in pos)
        held = sum(p["entry_price"] * p["qty"] for p in pos if p["status"] == "open" and p["entry_price"] and p["qty"] is not None)
        exp = S.STARTING_EQUITY_USD + realized - held
        if abs(exp - cash) > 0.01:
            issues.append(_issue("error", None, "cash", f"cash {cash:.4f} != start + realized - open cost basis {exp:.4f}"))
    return issues
