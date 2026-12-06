"""Risk agent: hard-coded rules. No other agent can override these.

Pure functions over a small state dict so they're easy to unit test.
state keys: day, day_start_equity, kill_switch, kill_reason, loss_streak, pause_until
"""
import settings as S


def new_state(equity, day):
    return {"day": day, "day_start_equity": equity, "kill_switch": False, "kill_reason": None,
            "loss_streak": 0, "pause_until": 0}


def position_size_usd(equity, cash):
    """Never more than MAX_PER_TRADE_PCT of equity, never more than free cash."""
    return max(0.0, min(equity * S.MAX_PER_TRADE_PCT, cash))


def stop_price_for(entry_price, side):
    if side == "long":
        return entry_price * (1 + S.STOP_LOSS_PCT)
    return entry_price * (1 - S.STOP_LOSS_PCT)


def check_entry(state, *, equity, cash, open_count, notional, entry_price, stop_price, side,
                est_slippage_pct, now):
    """Return (ok, reason). Every new position must pass all of these."""
    if state.get("kill_switch"):
        return False, f"kill switch on ({state.get('kill_reason')})"
    if now < state.get("pause_until", 0):
        return False, f"loss-streak pause for {int((state['pause_until'] - now) / 60) + 1} more min"
    if open_count >= S.MAX_OPEN_POSITIONS:
        return False, f"max open positions {S.MAX_OPEN_POSITIONS} reached"
    if stop_price is None or entry_price is None or stop_price <= 0:
        return False, "no stop-loss on order"
    if side == "long" and not stop_price < entry_price:
        return False, "stop not below entry for long"
    if side == "short" and not stop_price > entry_price:
        return False, "stop not above entry for short"
    stop_dist = abs(stop_price / entry_price - 1)
    if stop_dist > abs(S.STOP_LOSS_PCT) + 1e-9:
        return False, f"stop {stop_dist:.1%} wider than {abs(S.STOP_LOSS_PCT):.0%} limit"
    cap = equity * S.MAX_PER_TRADE_PCT
    if notional > cap + 1e-6:
        return False, f"size ${notional:.2f} > cap ${cap:.2f} ({S.MAX_PER_TRADE_PCT:.0%} of equity)"
    if notional > cash + 1e-6:
        return False, f"size ${notional:.2f} > free cash ${cash:.2f}"
    if notional < S.MIN_TRADE_USD:
        return False, f"size ${notional:.2f} below minimum ${S.MIN_TRADE_USD}"
    if est_slippage_pct is None:
        return False, "slippage unknown"
    if est_slippage_pct > S.MAX_SLIPPAGE_PCT:
        return False, f"slippage {est_slippage_pct:.2%} > max {S.MAX_SLIPPAGE_PCT:.0%}"
    return True, "risk ok"


def update_daily(state, equity, day):
    """Roll the day; trip the kill switch at the daily loss limit. Returns True if it just tripped."""
    if state["day"] != day:
        state.update(day=day, day_start_equity=equity, loss_streak=0)
        # kill switch is NOT auto-cleared: a human resets it.
    if state.get("kill_switch"):
        return False
    dd = equity / state["day_start_equity"] - 1
    if dd <= S.DAILY_LOSS_LIMIT_PCT:
        state["kill_switch"] = True
        state["kill_reason"] = f"daily loss {dd:.1%} <= {S.DAILY_LOSS_LIMIT_PCT:.0%}"
        return True
    return False


def record_close(state, pnl, now):
    """Track the losing streak; pause new entries after LOSS_STREAK_PAUSE losses in a row."""
    if pnl < 0:
        state["loss_streak"] = state.get("loss_streak", 0) + 1
        if state["loss_streak"] >= S.LOSS_STREAK_PAUSE:
            state["pause_until"] = now + S.LOSS_STREAK_PAUSE_MIN * 60
            state["loss_streak"] = 0
            return True
    else:
        state["loss_streak"] = 0
    return False
