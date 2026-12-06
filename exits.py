"""Exit watcher: stops, take-profit tiers (a third each), stop to entry after tier 1, trailing."""
import settings as S


def evaluate(pos, mark):
    """pos: dict with side, entry_price, stop_price, peak_price, tiers_hit, qty, orig_qty.
    Returns (action, qty_to_sell, reason, updates). action in {None, 'close', 'partial'}."""
    d = 1 if pos["side"] == "long" else -1
    entry, stop = pos["entry_price"], pos["stop_price"]
    peak = pos.get("peak_price") or entry
    peak = max(peak, mark) if d > 0 else min(peak, mark)
    upd = {"peak_price": peak, "last_mark": mark}
    tiers = pos.get("tiers_hit", 0)
    if tiers >= 1:   # trailing after tier 1
        trail = peak * (1 - S.TRAIL_PCT_AFTER_TP1) if d > 0 else peak * (1 + S.TRAIL_PCT_AFTER_TP1)
        stop = max(stop, trail) if d > 0 else min(stop, trail)
        upd["stop_price"] = stop
    if (d > 0 and mark <= stop) or (d < 0 and mark >= stop):
        kind = "stop-loss" if tiers == 0 else ("breakeven/trailing stop")
        return "close", pos["qty"], f"{kind} hit: mark {mark:.6g} vs stop {stop:.6g}", upd
    pnl_pct = d * (mark / entry - 1)
    if tiers < len(S.TAKE_PROFIT_TIERS) and pnl_pct >= S.TAKE_PROFIT_TIERS[tiers]:
        last = tiers == len(S.TAKE_PROFIT_TIERS) - 1
        q = pos["qty"] if last else min(pos["qty"], pos["orig_qty"] * S.TAKE_PROFIT_SELL_FRACTION)
        upd["tiers_hit"] = tiers + 1
        if tiers + 1 >= S.MOVE_STOP_TO_ENTRY_AFTER_TIER:
            upd["stop_price"] = max(upd.get("stop_price", stop), entry) if d > 0 else min(upd.get("stop_price", stop), entry)
        return ("close" if last or q >= pos["qty"] else "partial"), q, \
            f"take-profit tier {tiers + 1} (+{S.TAKE_PROFIT_TIERS[tiers]:.0%}) at {pnl_pct:+.1%}", upd
    return None, 0, None, upd
