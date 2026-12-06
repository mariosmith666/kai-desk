"""Data-quality agent (v0.2): classify feeds and position marks. Bad data is labeled, never patched."""
import time
import settings as S


def classify_feed(row, now=None):
    """row: feed_status dict. Returns (state, detail). States: OK, STALE, RATE_LIMITED, MISSING, ERROR,
    ON_DEMAND_OK (on-demand feeds have no staleness clock; judged by their last result)."""
    now = time.time() if now is None else now
    name = row["name"]
    ok_ts, err_ts, r429 = row.get("last_ok_ts"), row.get("last_error_ts"), row.get("last_429_ts")
    age = (now - ok_ts) if ok_ts else None
    rl_latest = bool(r429) and (not ok_ts or r429 >= ok_ts)
    err_latest = bool(err_ts) and (not ok_ts or err_ts >= ok_ts)
    if name in S.FEED_STALE_SEC:
        thr = S.FEED_STALE_SEC[name]
        if ok_ts is None:
            return ("RATE_LIMITED" if rl_latest else "MISSING"), "never returned good data"
        if age > thr:
            return ("RATE_LIMITED" if rl_latest else "STALE"), f"last good {age:.0f}s ago (limit {thr}s)"
        return "OK", f"last good {age:.0f}s ago"
    # on-demand feeds
    if ok_ts is None:
        return ("RATE_LIMITED" if rl_latest else ("ERROR" if err_ts else "MISSING")), "no successful call yet"
    if rl_latest:
        return "RATE_LIMITED", f"last call rate-limited (429); last good {age:.0f}s ago"
    if err_latest:
        return "ERROR", f"last call failed; last good {age:.0f}s ago"
    return "ON_DEMAND_OK", f"last call ok {age:.0f}s ago"


def mark_reliable(pos, now=None, bot_alive=True):
    """A position's mark counts only if the bot is alive, the mark is recent and came from a fresh feed."""
    now = time.time() if now is None else now
    if not bot_alive:
        return False, "bot not heartbeating"
    if pos.get("last_mark") is None or not pos.get("mark_ts"):
        return False, "no timestamped mark"
    if pos.get("price_state") == "UNRELIABLE":
        return False, "price feed stale/unavailable at last check"
    age = now - pos["mark_ts"]
    if age > S.MARK_MAX_AGE_SEC:
        return False, f"mark is {age:.0f}s old (limit {S.MARK_MAX_AGE_SEC}s)"
    return True, f"mark {age:.0f}s old"
