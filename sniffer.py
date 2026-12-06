"""Sniffer agent: only flags candidates. It never decides to trade."""
import time, datetime
import settings as S


def history_issue(candles, now=None):
    """Why the 1m history can't be trusted for a 5m signal, or None if it can.
    v0.2: the last 7 candles must be consecutive minutes and current; a sleep/restart gap
    otherwise makes "5m" span hours (the 07:29 Nov 28 bug)."""
    n = len(candles or [])
    if n < 7:
        return f"candles {n}/7 (history not ready)"
    last7 = candles[-7:]
    for a, b in zip(last7, last7[1:]):
        if b["t"] - a["t"] != 60000:
            return f"candle history has a {int((b['t'] - a['t']) / 60000) - 1}-minute hole (waiting for 7 contiguous minutes)"
    if now is not None:
        cur = int(now * 1000) // 60000 * 60000
        if cur - candles[-1]["t"] > 60000:
            return f"latest candle is {int((cur - candles[-1]['t']) / 60000)} min old (stale history)"
    return None


def perps_metrics(candles, mid, now=None):
    """5m return, last-1m volume vs 30m average, EMA30 of closes. None = not computable from valid data."""
    if mid is None or history_issue(candles, now if now is not None else time.time()):
        return None
    closes = [c["c"] for c in candles]
    ret5 = mid / closes[-6] - 1
    vols = [c["v"] for c in candles]
    last_v = vols[-2]                      # last COMPLETED minute
    base = vols[-32:-2] if len(vols) >= 32 else vols[:-2]
    avg_v = sum(base) / len(base) if base else None
    vol_x = (last_v / avg_v) if avg_v else None
    k = 2 / 31
    ema = closes[0]
    for c in closes[1:]:
        ema = c * k + ema * (1 - k)
    return {"ret5m": ret5, "vol_x": vol_x, "ema30": ema, "mid": mid}


def perps_flag(m):
    """Return reason string if flagged, else None."""
    if m is None:
        return None
    if abs(m["ret5m"]) >= S.PERPS_SNIFF_MOVE_PCT:
        return f"5m move {m['ret5m']:+.2%}"
    if m["vol_x"] is not None and m["vol_x"] >= S.PERPS_SNIFF_VOL_X:
        return f"1m volume {m['vol_x']:.1f}x avg"
    return None


def _age_minutes(tok):
    ts = (tok.get("firstPool") or {}).get("createdAt") or tok.get("createdAt")
    if not ts:
        return None
    try:
        t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (time.time() - t.timestamp()) / 60


def meme_flag(tok):
    """New pool with a volume spike. Returns (reason, metrics) or (None, metrics_with_skip_reason)."""
    age = _age_minutes(tok)
    s5 = tok.get("stats5m") or {}
    s1h = tok.get("stats1h") or {}
    v5 = (s5.get("buyVolume") or 0) + (s5.get("sellVolume") or 0)
    v1h = (s1h.get("buyVolume") or 0) + (s1h.get("sellVolume") or 0)
    # average 5m volume over the last hour (or over the pool's life if younger than 1h)
    windows = max(1.0, min(12.0, (age or 0) / 5))
    avg5 = v1h / windows if v1h else None
    spike = v5 / avg5 if avg5 else None
    m = {"age_min": age, "vol5m": v5, "vol1h": v1h, "spike_x": spike, "liq": tok.get("liquidity")}
    if age is None:
        return None, m, "pool age unknown"
    if age < S.MEME_MIN_AGE_MIN:
        return None, m, f"too young ({age:.0f}m < {S.MEME_MIN_AGE_MIN}m)"
    if age > S.MEME_MAX_AGE_HOURS * 60:
        return None, m, f"not new (pool {age / 60:.0f}h old)"
    if v5 < S.MEME_SNIFF_MIN_VOL5M_USD:
        return None, m, f"5m volume ${v5:,.0f} < ${S.MEME_SNIFF_MIN_VOL5M_USD:,}"
    if spike is None or spike < S.MEME_SNIFF_VOL_SPIKE_X:
        return None, m, f"no volume spike ({'unknown' if spike is None else f'{spike:.1f}x'})"
    return f"new pool {age:.0f}m old, 5m vol ${v5:,.0f} ({spike:.1f}x)", m, None
