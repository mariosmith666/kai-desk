"""Gatekeeper agent: safety checks. Unknown = REJECTED. Returns (ok, reason, facts)."""
import time
import settings as S
from sniffer import _age_minutes


def depth_within(levels, mid, pct):
    """USD notional resting within pct of mid on one side."""
    tot = 0.0
    for px, sz in levels:
        if abs(px / mid - 1) > pct:
            break
        tot += px * sz
    return tot


def perps_gate(book, ctx, side, notional):
    if book is None or ctx is None:
        return False, "book/context unknown (feed failed)", {}
    age = time.time() - book["ts"]
    max_age = 60 if book.get("ws") else S.PERPS_MAX_BOOK_AGE_SEC
    if age > max_age:
        return False, f"book stale ({age:.0f}s)", {}
    bid, ask = book["bids"][0][0], book["asks"][0][0]
    mid = (bid + ask) / 2
    spread_bps = (ask - bid) / mid * 1e4
    depth = depth_within(book["asks"] if side == "long" else book["bids"], mid, 0.005)
    funding = ctx.get("funding")
    facts = {"spread_bps": round(spread_bps, 2), "depth_usd": round(depth), "funding_hr": funding}
    if spread_bps > S.PERPS_MAX_SPREAD_BPS:
        return False, f"spread {spread_bps:.1f}bps > {S.PERPS_MAX_SPREAD_BPS}", facts
    if depth < notional * S.PERPS_MIN_DEPTH_X:
        return False, f"depth ${depth:,.0f} < {S.PERPS_MIN_DEPTH_X}x order", facts
    if funding is None:
        return False, "funding unknown", facts
    if abs(funding) > S.PERPS_MAX_ABS_FUNDING_HR:
        return False, f"funding {funding:.4%}/h too extreme", facts
    return True, f"spread {spread_bps:.2f}bps, depth ${depth:,.0f}, funding {funding:.4%}/h", facts


def meme_gate(tok, pair, chain):
    """tok = Jupiter/Gecko record; pair = DexScreener best pair (or None);
    chain = RPC authorities + optional top_holders_pct (None = not fetched/failed).
    v0.2 restores the original v0.1 strictness: Jupiter audit AND on-chain check must both confirm
    mint+freeze revoked, and BOTH liquidity sources must be known and above the floor.
    Unknown anything = reject. Callers may pass chain=None first; a reason starting with
    "on-chain" means everything else passed and the RPC check is the only thing missing."""
    audit = tok.get("audit") or {}
    jl = tok.get("liquidity")
    dl = ((pair or {}).get("liquidity") or {}).get("usd")
    top = audit.get("topHoldersPercentage")
    if top is None and chain and chain.get("top_holders_pct") is not None:
        top = chain["top_holders_pct"]
    facts = {"mint_disabled": audit.get("mintAuthorityDisabled"), "freeze_disabled": audit.get("freezeAuthorityDisabled"),
             "top_holders_pct": top, "dev_pct": audit.get("devBalancePercentage"),
             "jup_liq": jl, "dex_liq": dl, "chain": chain}
    if audit.get("mintAuthorityDisabled") is not True:
        return False, "mint authority not revoked/unknown (Jupiter audit)", facts
    if audit.get("freezeAuthorityDisabled") is not True:
        return False, "freeze authority not revoked/unknown (Jupiter audit)", facts
    age = _age_minutes(tok)
    if age is None or age < S.MEME_MIN_AGE_MIN:
        return False, "pool too young/unknown age", facts
    if jl is None:
        return False, "token-list liquidity unknown", facts
    if jl < S.MEME_LIQUIDITY_FLOOR_USD:
        return False, f"liquidity ${jl:,.0f} < floor ${S.MEME_LIQUIDITY_FLOOR_USD:,}", facts
    dev = audit.get("devBalancePercentage")
    if dev is not None and dev > S.MEME_MAX_DEV_BALANCE_PCT:
        return False, f"dev holds {dev:.1f}% > {S.MEME_MAX_DEV_BALANCE_PCT}%", facts
    if dl is None:
        return False, "DexScreener liquidity unknown (cross-check failed)", facts
    if dl < S.MEME_LIQUIDITY_FLOOR_USD:
        return False, f"DexScreener liquidity ${dl:,.0f} < floor", facts
    if chain is None:
        return False, "on-chain mint/freeze check unknown (RPC failed or not fetched)", facts
    if chain.get("mint_authority") or chain.get("freeze_authority"):
        return False, "on-chain: mint or freeze authority still set", facts
    if top is None:
        return False, "top-holder concentration unknown", facts
    if top > S.MEME_MAX_TOP_HOLDERS_PCT:
        return False, f"top holders {top:.0f}% > {S.MEME_MAX_TOP_HOLDERS_PCT:.0f}%", facts
    return True, f"mint+freeze revoked (Jupiter+chain), liq ${min(jl, dl):,.0f}, top holders {top:.0f}%", facts
