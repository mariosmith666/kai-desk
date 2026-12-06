"""Scorer agent: perps = 5-check vote + heuristic edge after costs; memes = gate score 0..1."""
import math
import settings as S


def perps_vote(m, book, ctx):
    """Direction from 5m momentum; each check votes agree/disagree. Returns dict."""
    d = 1 if m["ret5m"] > 0 else -1
    side = "long" if d > 0 else "short"
    bids = sum(px * sz for px, sz in book["bids"][:10])
    asks = sum(px * sz for px, sz in book["asks"][:10])
    imb = (bids - asks) / (bids + asks) if bids + asks else 0
    funding = ctx.get("funding") or 0
    votes = {
        "momentum": abs(m["ret5m"]) >= 0.001,
        "trend": d * (m["mid"] - m["ema30"]) > 0,
        "book": d * imb > 0.10,
        "funding": d * funding <= S.PERPS_FUNDING_OK_HR,
        "volume": m["vol_x"] is not None and m["vol_x"] >= 1.5,
    }
    n = sum(votes.values())
    bid, ask = book["bids"][0][0], book["asks"][0][0]
    mid = (bid + ask) / 2
    spread_bps = (ask - bid) / mid * 1e4
    return {"side": side, "votes": votes, "n": n, "imbalance": round(imb, 3), "spread_bps": spread_bps}


def perps_edge_bps(m, n_votes, spread_bps, est_slip_bps):
    """HEURISTIC, not a backtested edge: half the recent 5m move, scaled by agreement,
    minus round-trip taker fees, spread and slippage both ways."""
    gross = min(abs(m["ret5m"]) * 1e4 * 0.5, 100) * (n_votes / 5)
    cost = 2 * S.PERPS_TAKER_FEE * 1e4 + spread_bps + 2 * est_slip_bps
    return gross - cost, gross, cost


def _clip(x):
    return max(0.0, min(1.0, x))


def meme_score(tok, pair, spike_x):
    s5 = tok.get("stats5m") or {}
    audit = tok.get("audit") or {}
    # v0.2: score the same (conservative) liquidity the gate checked: the lower of the known sources
    liqs = [x for x in (tok.get("liquidity"), ((pair or {}).get("liquidity") or {}).get("usd")) if x is not None]
    liq = min(liqs) if liqs else 0
    bv, sv = s5.get("buyVolume") or 0, s5.get("sellVolume") or 0
    buy_share = bv / (bv + sv) if bv + sv else 0.5
    traders = s5.get("numTraders") or 0
    organic = tok.get("organicScore") or 0
    top = audit.get("topHoldersPercentage") or 100
    parts = {
        "liquidity": (0.20, _clip(math.log10(max(liq, 1) / S.MEME_LIQUIDITY_FLOOR_USD) / math.log10(20))),
        "vol_spike": (0.20, _clip(((spike_x or 1) - 1) / 3)),
        "buy_pressure": (0.15, _clip((buy_share - 0.5) / 0.2)),
        "traders": (0.15, _clip(traders / 100)),
        "organic": (0.15, _clip(organic / 100)),
        "holders_spread": (0.15, _clip(1 - top / S.MEME_MAX_TOP_HOLDERS_PCT * 0.8)),
    }
    score = sum(w * v for w, v in parts.values())
    return round(score, 3), {k: round(v, 2) for k, (w, v) in parts.items()}
