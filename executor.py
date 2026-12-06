"""Paper executor: fills against the REAL order book (perps) or a REAL Jupiter quote (memes),
with real fee estimates and slippage. It never signs or sends a transaction."""
import feeds
import settings as S


def walk_book(levels, qty):
    """Average fill price for qty walking the given side. None if the book can't fill it."""
    left, cost = qty, 0.0
    for px, sz in levels:
        take = min(left, sz)
        cost += take * px
        left -= take
        if left <= 1e-12:
            return cost / qty
    return None


def perps_fill(book, action, usd=None, qty=None):
    """action 'buy' lifts asks, 'sell' hits bids. Give usd (entry) or qty (exit)."""
    bid, ask = book["bids"][0][0], book["asks"][0][0]
    mid = (bid + ask) / 2
    if qty is None:
        qty = usd / mid
    levels = book["asks"] if action == "buy" else book["bids"]
    avg = walk_book(levels, qty)
    if avg is None:
        return None
    notional = avg * qty
    return {"qty": qty, "price": avg, "ref": mid, "usd": notional,
            "fee": notional * S.PERPS_TAKER_FEE, "slip": abs(avg / mid - 1), "source": "hyperliquid l2Book"}


async def meme_buy(http, mint, decimals, usd, ref_price):
    q = await feeds.jup_quote(http, S.USDC_MINT, mint, usd * 1e6)
    if q is None:
        return None
    qty = int(q["outAmount"]) / 10 ** decimals
    if qty <= 0:
        return None
    avg = usd / qty
    impact = float(q.get("priceImpactPct") or 0)
    slip = max(impact, (avg / ref_price - 1) if ref_price else impact)
    route = "+".join(r["swapInfo"].get("label", "?") for r in q.get("routePlan", []))
    return {"qty": qty, "price": avg, "ref": ref_price, "usd": usd, "fee": S.MEME_NETWORK_FEE_USD,
            "slip": max(slip, 0.0), "source": f"jupiter quote ({route})"}


async def meme_sell(http, mint, decimals, qty, ref_price):
    q = await feeds.jup_quote(http, mint, S.USDC_MINT, qty * 10 ** decimals)
    if q is None:
        return None
    usd = int(q["outAmount"]) / 1e6
    avg = usd / qty
    impact = float(q.get("priceImpactPct") or 0)
    slip = max(impact, (1 - avg / ref_price) if ref_price else impact)
    return {"qty": qty, "price": avg, "ref": ref_price, "usd": usd, "fee": S.MEME_NETWORK_FEE_USD,
            "slip": max(slip, 0.0), "source": "jupiter quote"}
