"""Read-only, keyless market data feeds. A failed or stale feed returns None -> the caller skips.

Hyperliquid public info API (perps), Jupiter lite token/price/quote API + DexScreener (memes),
Solana public RPC (mint/freeze authority cross-check). Nothing here signs or sends anything.
"""
import asyncio, time
from urllib.parse import urlparse
import aiohttp
import settings as S
import db


class FeedError(Exception):
    pass


class Http:
    """Polite HTTP: per-host min interval, timeout, exponential backoff after failures."""

    def __init__(self, con):
        self.con = con
        self.session = None
        self.next_ok = {}      # host -> earliest next request time
        self.fails = {}        # host -> consecutive failures
        self.locks = {}
        self.last_429 = {}     # host -> was the last failure a rate limit

    async def start(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=S.HTTP_TIMEOUT_SEC),
                                             headers={"User-Agent": "kai-desk-paper/0.1"})

    async def close(self):
        if self.session:
            await self.session.close()

    async def request(self, feed, method, url, json_body=None):
        host = urlparse(url).hostname
        lock = self.locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self.next_ok.get(host, 0) - time.time()
            if wait > 0:
                if wait > 10:   # in backoff: don't block the loop, just skip this round
                    cause = "after rate limit" if self.last_429.get(host) else "after errors"
                    db.feed_err(self.con, feed, f"skipped: in backoff {wait:.0f}s {cause}")
                    return None
                await asyncio.sleep(wait)
            t0 = time.time()
            try:
                async with self.session.request(method, url, json=json_body) as r:
                    if r.status != 200:
                        raise FeedError(f"HTTP {r.status}")
                    data = await r.json(content_type=None)
                    if data is None or (isinstance(data, dict) and data.get("code") == 429):
                        raise FeedError("empty/rate-limited body")
                lat = (time.time() - t0) * 1000
                self.fails[host] = 0
                self.last_429[host] = False
                self.next_ok[host] = time.time() + S.MIN_INTERVAL_SEC.get(host, 1.0)
                db.feed_ok(self.con, feed, round(lat, 1))
                return data
            except Exception as e:  # timeout, HTTP error, bad JSON
                self.last_429[host] = "429" in str(e) or "rate-limited" in str(e)
                n = self.fails.get(host, 0) + 1
                self.fails[host] = n
                self.next_ok[host] = time.time() + min(S.MAX_BACKOFF_SEC, 2 ** n)
                db.feed_err(self.con, feed, f"{type(e).__name__}: {e}")
                return None


# ---------------- Hyperliquid (perps) ----------------

async def hl_contexts(http):
    """{coin: {mark, mid, oracle, funding, oi, day_ntl_vlm}} for settings coins, or None."""
    d = await http.request("hl.meta", "POST", S.HL_INFO_URL, {"type": "metaAndAssetCtxs"})
    if not d or len(d) != 2:
        return None
    out = {}
    for u, c in zip(d[0]["universe"], d[1]):
        if u["name"] in S.PERPS_COINS:
            f = lambda k: float(c[k]) if c.get(k) not in (None, "") else None
            out[u["name"]] = {"mark": f("markPx"), "mid": f("midPx"), "oracle": f("oraclePx"),
                              "funding": f("funding"), "oi": f("openInterest"),
                              "day_ntl_vlm": f("dayNtlVlm"), "ts": time.time()}
    return out


async def hl_book(http, coin):
    d = await http.request(f"hl.book", "POST", S.HL_INFO_URL, {"type": "l2Book", "coin": coin})
    if not d or "levels" not in d:
        return None
    bids = [(float(l["px"]), float(l["sz"])) for l in d["levels"][0]]
    asks = [(float(l["px"]), float(l["sz"])) for l in d["levels"][1]]
    if not bids or not asks:
        return None
    return {"coin": coin, "bids": bids, "asks": asks, "ts": time.time(), "exch_ms": d.get("time")}


async def hl_candles(http, coin, minutes=60):
    end = int(time.time() * 1000)
    d = await http.request("hl.candles", "POST", S.HL_INFO_URL,
                           {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1m",
                                                               "startTime": end - minutes * 60000, "endTime": end}})
    if not isinstance(d, list) or not d:
        return None
    return [{"t": c["t"], "c": float(c["c"]), "v": float(c["v"])} for c in d]


# ---------------- Memes (Solana) ----------------

async def jup_recent(http):
    d = await http.request("jup.tokens", "GET", f"{S.JUP_BASE}/tokens/v2/recent")
    return d if isinstance(d, list) else None


async def jup_trending(http, interval="5m", limit=50):
    d = await http.request("jup.tokens", "GET", f"{S.JUP_BASE}/tokens/v2/toptrending/{interval}?limit={limit}")
    return d if isinstance(d, list) else None


async def dex_pairs(http, mints):
    """{mint: best_pair_dict} by USD liquidity, via DexScreener (max 30 per call)."""
    out = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        d = await http.request("dexscreener", "GET", f"{S.DEXSCREENER_BASE}/tokens/v1/solana/{','.join(chunk)}")
        if not isinstance(d, list):
            return None
        for p in d:
            m = p.get("baseToken", {}).get("address")
            liq = (p.get("liquidity") or {}).get("usd") or 0
            if m and (m not in out or liq > ((out[m].get("liquidity") or {}).get("usd") or 0)):
                out[m] = p
    return out


async def rpc_mint_authorities(http, mint):
    """(mint_authority, freeze_authority) from chain; None if unknown."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
            "params": [mint, {"encoding": "jsonParsed"}]}
    d = await http.request("solana.rpc", "POST", S.SOLANA_RPC_URL, body)
    try:
        info = d["result"]["value"]["data"]["parsed"]["info"]
        return {"mint_authority": info.get("mintAuthority"), "freeze_authority": info.get("freezeAuthority")}
    except (TypeError, KeyError):
        return None


async def jup_quote(http, input_mint, output_mint, amount_raw):
    url = (f"{S.JUP_BASE}/swap/v1/quote?inputMint={input_mint}&outputMint={output_mint}"
           f"&amount={int(amount_raw)}&slippageBps={int(S.MAX_SLIPPAGE_PCT * 10000)}")
    d = await http.request("jup.quote", "GET", url)
    if not d or "outAmount" not in d:
        return None
    return d


async def jup_token(http, mint):
    """Look up one mint on Jupiter (audit, liquidity, etc.). None if the feed fails."""
    d = await http.request("jup.tokens", "GET", f"{S.JUP_BASE}/tokens/v2/search?query={mint}")
    if not isinstance(d, list):
        return None
    for t in d:
        if t.get("id") == mint:
            return t
    return None


def _f(x, default=0.0):
    try:
        return float(x) if x is not None else default
    except (TypeError, ValueError):
        return default


_STABLE = None
def _stable():
    global _STABLE
    if _STABLE is None:
        _STABLE = {S.USDC_MINT, S.WSOL_MINT, S.USDT_MINT}
    return _STABLE


def gecko_pool_to_tok(pool):
    """Map a GeckoTerminal pool into the Jupiter-shaped record meme_flag expects."""
    attr = pool.get("attributes") or {}
    rel = pool.get("relationships") or {}
    def mid(which):
        i = ((rel.get(which) or {}).get("data") or {}).get("id") or ""
        return i.split("solana_", 1)[-1] if i else ""
    base, quote = mid("base_token"), mid("quote_token")
    if not base:
        return None
    name = attr.get("name") or "?"
    if base in _stable() and quote and quote not in _stable():
        mint, price, sym = quote, attr.get("quote_token_price_usd"), name.split("/")[-1].strip()
    else:
        mint, price, sym = base, attr.get("base_token_price_usd"), name.split("/")[0].strip()
    vol, tx = attr.get("volume_usd") or {}, (attr.get("transactions") or {}).get("m5") or {}
    v5, v1h = _f(vol.get("m5")), _f(vol.get("h1"))
    buys, sells = tx.get("buys") or 0, tx.get("sells") or 0
    tot = buys + sells
    bv, sv = (v5 * buys / tot, v5 * sells / tot) if tot else (v5 / 2.0, v5 / 2.0)
    return {"id": mint, "symbol": sym, "usdPrice": _f(price, None), "liquidity": _f(attr.get("reserve_in_usd"), None),
            "decimals": 6, "firstPool": {"createdAt": attr.get("pool_created_at")},
            "stats5m": {"buyVolume": bv, "sellVolume": sv, "numBuys": buys, "numSells": sells,
                        "numTraders": tx.get("unique_traders") or 0},
            "stats1h": {"buyVolume": v1h / 2.0, "sellVolume": v1h / 2.0},
            "audit": {}, "source": "geckoterminal"}


async def gecko_pools(http, kind="trending_pools"):
    """kind is 'trending_pools' or 'new_pools'. Returns a list of token records, or None."""
    q = "?duration=1h" if kind == "trending_pools" else ""
    d = await http.request("gecko.pools", "GET", f"{S.GECKO_BASE}/networks/solana/{kind}{q}")
    if not d or not isinstance(d.get("data"), list):
        return None
    out, seen = [], set()
    for p in d["data"]:
        t = gecko_pool_to_tok(p)
        if t and t["id"] not in seen and t["id"] not in _stable():
            seen.add(t["id"])
            out.append(t)
    return out


async def rpc_safety(http, mint):
    """On-chain mint/freeze authorities + top-20 holder share. None if the RPC call fails."""
    auth = await rpc_mint_authorities(http, mint)
    if auth is None:
        return None
    largest = await http.request("solana.rpc", "POST", S.SOLANA_RPC_URL,
                                 {"jsonrpc": "2.0", "id": 1, "method": "getTokenLargestAccounts", "params": [mint]})
    supply = await http.request("solana.rpc", "POST", S.SOLANA_RPC_URL,
                                {"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [mint]})
    try:
        total = float(supply["result"]["value"]["amount"])
        top = sum(float(a["amount"]) for a in largest["result"]["value"])
        auth["top_holders_pct"] = (100.0 * top / total) if total else None
    except (TypeError, KeyError, ValueError):
        auth["top_holders_pct"] = None
    return auth


# ---------------- Hyperliquid websocket (primary perps feed) ----------------
# The REST info API shares a per-IP weight budget; this box's egress IP gets intermittent 429s,
# so live books/funding/candles stream over the public websocket and REST is only a fallback.

HL_WS_URL = "wss://api.hyperliquid.xyz/ws"


async def hl_ws_stream(http, desk, stop):
    backoff = 1
    while not stop.is_set():
        try:
            async with http.session.ws_connect(HL_WS_URL, heartbeat=None, timeout=S.HTTP_TIMEOUT_SEC) as ws:
                for coin in S.PERPS_COINS:
                    for sub in ({"type": "l2Book", "coin": coin}, {"type": "activeAssetCtx", "coin": coin},
                                {"type": "trades", "coin": coin}):
                        await ws.send_json({"method": "subscribe", "subscription": sub})
                backoff = 1
                last_ping = time.time()
                since_ms = time.time() * 1000   # ignore the recent-trades snapshot sent on subscribe
                last_data = time.time()
                while not stop.is_set():
                    if time.time() - last_ping > 30:
                        await ws.send_json({"method": "ping"})
                        last_ping = time.time()
                    try:
                        msg = await ws.receive(timeout=5)
                    except asyncio.TimeoutError:
                        msg = None
                    if time.time() - last_data > 30:   # watchdog: silent socket = reconnect
                        raise FeedError("ws silent >30s, reconnecting")
                    if msg is None:
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        raise FeedError(f"ws closed ({msg.type})")
                    d = msg.json()
                    ch, data = d.get("channel"), d.get("data")
                    if ch in ("l2Book", "activeAssetCtx", "trades"):
                        last_data = time.time()
                        desk.ws_alive_ts = last_data
                    if ch == "l2Book":
                        bids = [(float(l["px"]), float(l["sz"])) for l in data["levels"][0]]
                        asks = [(float(l["px"]), float(l["sz"])) for l in data["levels"][1]]
                        if bids and asks:
                            desk.books[data["coin"]] = {"coin": data["coin"], "bids": bids, "asks": asks,
                                                        "ts": time.time(), "exch_ms": data.get("time"), "ws": True}
                            db.feed_ok(http.con, "hl.ws.book", round(time.time() * 1000 - data["time"], 1))
                    elif ch == "activeAssetCtx":
                        c = data["ctx"]
                        f = lambda k: float(c[k]) if c.get(k) not in (None, "") else None
                        desk.ctx[data["coin"]] = {"mark": f("markPx"), "mid": f("midPx"), "oracle": f("oraclePx"),
                                                  "funding": f("funding"), "oi": f("openInterest"),
                                                  "day_ntl_vlm": f("dayNtlVlm"), "ts": time.time()}
                        db.feed_ok(http.con, "hl.ws.ctx", 0)
                    elif ch == "trades":
                        # Build 1m volume ourselves: the ws candle channel only pushes sporadic
                        # updates, so its "last completed minute" volume was badly understated.
                        for tr in data:
                            if tr["time"] < since_ms:
                                continue
                            cs = desk.candles.setdefault(tr["coin"], [])
                            t = tr["time"] // 60000 * 60000
                            px, sz = float(tr["px"]), float(tr["sz"])
                            if cs and cs[-1]["t"] == t:
                                cs[-1]["c"] = px
                                cs[-1]["v"] += sz
                            elif not cs or t > cs[-1]["t"]:
                                cs.append({"t": t, "c": px, "v": sz, "live": True})
                                del cs[:-120]
        except Exception as e:
            db.feed_err(http.con, "hl.ws", f"{type(e).__name__}: {e}")
            for _ in range(int(backoff)):
                if stop.is_set():
                    return
                await asyncio.sleep(1)
            backoff = min(S.MAX_BACKOFF_SEC, backoff * 2)
