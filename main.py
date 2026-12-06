"""Kai Desk orchestrator: one asyncio process running both sleeves in PAPER mode."""
import asyncio, json, os, signal, time, datetime
import settings as S
import db, feeds, risk, sniffer, gatekeeper, scorer, executor, exits, monitor, health, integrity

assert S.MODE == "PAPER", "This build has no live path. Paper only."


class Desk:
    def __init__(self):
        self.con = db.connect()
        self.http = feeds.Http(self.con)
        self.lock = asyncio.Lock()
        self.stop = asyncio.Event()
        self.cash = db.get_state(self.con, "cash", S.STARTING_EQUITY_USD)
        self.rs = db.get_state(self.con, "risk") or risk.new_state(S.STARTING_EQUITY_USD, self.today())
        self.ctx, self.books, self.candles = {}, {}, {}
        self.last_candle_fetch = {}  # coin -> last REST candle-history attempt
        self.last_ctx = 0
        self.ws_alive_ts = 0
        self.last_scan_log = {}
        self.cooldown = {}           # symbol -> until ts
        self.meme_marks = {}         # mint -> (price, ts)
        self.jup_cache = {"recent": (0, None), "trending": (0, None)}
        self.jup_turn = 0            # alternate recent vs trending to cut 429s
        self.last_funding_ts = time.time()
        self.stop_reason = None
        self.monitor = monitor.Monitor(self.con)
        self.save()

    # ---------- bookkeeping ----------
    @staticmethod
    def today():
        return datetime.date.today().isoformat()

    def save(self):
        db.set_state(self.con, "cash", self.cash)
        db.set_state(self.con, "risk", self.rs)

    def open_positions(self, sleeve=None):
        q = "SELECT * FROM positions WHERE status='open'" + (" AND sleeve=?" if sleeve else "")
        return [dict(r) for r in self.con.execute(q, (sleeve,) if sleeve else ())]

    def pos_value(self, p):
        d = 1 if p["side"] == "long" else -1
        mark = p["last_mark"] or p["entry_price"]
        if p["sleeve"] == "PERPS":
            return p["entry_price"] * p["qty"] + d * (mark - p["entry_price"]) * p["qty"]
        return p["qty"] * mark

    def equity(self):
        """Book equity from last marks (may be stale). Use equity_reliable() for decisions."""
        return self.cash + sum(self.pos_value(p) for p in self.open_positions())

    def equity_reliable(self):
        """(equity, None) when every open position has a reliable mark; else (None, reason).
        Never values a position at a stale or missing price."""
        bad = []
        for p in self.open_positions():
            ok, why = health.mark_reliable(p)
            if not ok:
                bad.append(f"{p['symbol']}: {why}")
        if bad:
            return None, "no reliable price for " + "; ".join(bad)
        return self.equity(), None

    def log(self, *a, **k):
        db.log_decision(self.con, *a, **k)

    def record_order(self, sleeve, symbol, side, kind, usd, qty, status, reason, pid=None):
        cur = self.con.execute("INSERT INTO orders(ts,sleeve,symbol,side,kind,req_usd,req_qty,status,reason,position_id)"
                               " VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (time.time(), sleeve, symbol, side, kind, usd, qty, status, reason, pid))
        return cur.lastrowid

    def record_fill(self, oid, symbol, side, f):
        self.con.execute("INSERT INTO fills(order_id,ts,symbol,side,qty,price,usd,fee_usd,slippage_pct,ref_price,source)"
                         " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (oid, time.time(), symbol, side, f["qty"], f["price"], f["usd"], f["fee"],
                          f["slip"], f["ref"], f["source"]))

    # ---------- open / reduce ----------
    def try_open(self, sleeve, symbol, side, fill, mint=None, decimals=None, why=""):
        """Risk check then book the paper position. Caller holds self.lock."""
        stop = risk.stop_price_for(fill["price"], side)
        eq, bad = self.equity_reliable()
        if eq is None:
            self.record_order(sleeve, symbol, side, "entry", fill["usd"], fill["qty"], "rejected", f"DEGRADED: {bad}")
            self.log(sleeve, "risk", symbol, "REJECT", f"DEGRADED: equity unknown ({bad}); no entry on unreliable data")
            return None
        ok, reason = risk.check_entry(self.rs, equity=eq, cash=self.cash, open_count=len(self.open_positions()),
                                      notional=fill["usd"], entry_price=fill["price"], stop_price=stop, side=side,
                                      est_slippage_pct=fill["slip"], now=time.time())
        if ok and fill["usd"] + fill["fee"] > self.cash:
            ok, reason = False, "not enough cash for size + fee"
        if not ok:
            self.record_order(sleeve, symbol, side, "entry", fill["usd"], fill["qty"], "rejected", reason)
            self.log(sleeve, "risk", symbol, "REJECT", reason, {"fill": fill})
            return None
        self.cash -= fill["usd"] + fill["fee"]
        cur = self.con.execute(
            "INSERT INTO positions(sleeve,symbol,mint,decimals,side,qty,orig_qty,entry_price,cost_usd,stop_price,"
            "peak_price,last_mark,opened_ts,status,realized_pnl,fees_paid,mark_ts,mark_source,price_state,integrity_flags)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sleeve, symbol, mint, decimals, side, fill["qty"], fill["qty"], fill["price"], fill["usd"], stop,
             fill["price"], fill["price"], time.time(), "open", -fill["fee"], fill["fee"], time.time(),
             fill["source"], "OK", "[]"))
        pid = cur.lastrowid
        oid = self.record_order(sleeve, symbol, side, "entry", fill["usd"], fill["qty"], "filled", why, pid)
        self.record_fill(oid, symbol, "buy" if side == "long" else "sell", fill)
        self.save()
        self.log(sleeve, "executor", symbol, "OPEN",
                 f"PAPER {side} ${fill['usd']:.2f} @ {fill['price']:.6g} (ref {fill['ref']:.6g}, slip {fill['slip']:.3%}, "
                 f"fee ${fill['fee']:.3f}), stop {stop:.6g} | {why}", {"pid": pid, "fill": fill})
        return pid

    def reduce(self, p, fill, reason, final):
        d = 1 if p["side"] == "long" else -1
        q = fill["qty"]
        pnl = d * (fill["price"] - p["entry_price"]) * q - fill["fee"]
        if p["sleeve"] == "PERPS":
            self.cash += p["entry_price"] * q + d * (fill["price"] - p["entry_price"]) * q - fill["fee"]
        else:
            self.cash += fill["usd"] - fill["fee"]
        newq = max(0.0, p["qty"] - q)
        status = "closed" if final or newq <= p["orig_qty"] * 1e-9 else "open"
        realized = p["realized_pnl"] + pnl
        self.con.execute("UPDATE positions SET qty=?, realized_pnl=?, fees_paid=fees_paid+?, status=?, closed_ts=?,"
                         " close_reason=? WHERE id=?",
                         (newq if status == "open" else 0, realized, fill["fee"], status,
                          time.time() if status == "closed" else None, reason if status == "closed" else None, p["id"]))
        oid = self.record_order(p["sleeve"], p["symbol"], p["side"], "exit" if status == "closed" else "partial",
                                fill["usd"], q, "filled", reason, p["id"])
        self.record_fill(oid, p["symbol"], "sell" if p["side"] == "long" else "buy", fill)
        self.log(p["sleeve"], "exits", p["symbol"], "CLOSE" if status == "closed" else "PARTIAL",
                 f"PAPER {reason}; sold {q:.6g} @ {fill['price']:.6g} (slip {fill['slip']:.3%}), "
                 f"leg pnl ${pnl:+.2f}" + (f", trade pnl ${realized:+.2f}" if status == "closed" else ""), {"fill": fill})
        if status == "closed":
            self.cooldown[p["symbol"]] = time.time() + 60 * (S.PERPS_COOLDOWN_MIN if p["sleeve"] == "PERPS" else S.MEME_COOLDOWN_MIN)
            if risk.record_close(self.rs, realized, time.time()):
                self.log("DESK", "risk", "-", "PAUSE", f"{S.LOSS_STREAK_PAUSE} losses in a row -> pausing entries {S.LOSS_STREAK_PAUSE_MIN} min")
        self.save()

    # ---------- perps sleeve ----------
    async def perps_loop(self):
        while not self.stop.is_set():
            try:
                await self.perps_tick()
            except Exception as e:
                self.log("PERPS", "desk", "-", "ERROR", f"tick failed, skipping: {type(e).__name__}: {e}")
            await self.sleep(S.PERPS_POLL_SEC)

    async def perps_tick(self):
        # Primary data arrives over the websocket (feeds.hl_ws_stream). REST is only used to seed
        # 1m candle history once per coin and as a fallback when the websocket book goes stale.
        # One REST candle fetch per tick, per-coin timer — a shared timer used to skip BTC/ETH
        # after a successful SOL seed.
        seeded = False
        for coin in S.PERPS_COINS:
            hist = [c for c in (self.candles.get(coin) or []) if not c.get("live")]
            if (not seeded and len(hist) < 32
                    and time.time() - self.last_candle_fetch.get(coin, 0) >= 15):
                c = await feeds.hl_candles(self.http, coin)
                if c:
                    live = [x for x in (self.candles.get(coin) or []) if x.get("live")]
                    first_live = live[0]["t"] if live else float("inf")
                    self.candles[coin] = [x for x in c if x["t"] < first_live] + live
                self.last_candle_fetch[coin] = time.time()
                seeded = True
            if not self.fresh_book(coin):
                b = await feeds.hl_book(self.http, coin)
                if b:
                    self.books[coin] = b
        if any(not self.ctx.get(c) or time.time() - self.ctx[c]["ts"] > S.PERPS_MAX_CTX_AGE_SEC for c in S.PERPS_COINS) \
                and time.time() - self.last_ctx >= S.PERPS_CTX_POLL_SEC:
            self.last_ctx = time.time()
            ctx = await feeds.hl_contexts(self.http)
            if ctx:
                self.ctx.update(ctx)
        async with self.lock:
            self.accrue_funding()
            await self.perps_exits()
            for coin in S.PERPS_COINS:
                self.perps_consider(coin)

    def fresh_book(self, coin):
        """Fresh = updated within 15s, or a websocket book (pushed on change) while the socket
        is demonstrably alive and the book is under 60s old. Otherwise stale -> skip."""
        b = self.books.get(coin)
        if not b:
            return None
        age = time.time() - b["ts"]
        if age <= S.PERPS_MAX_BOOK_AGE_SEC:
            return b
        if b.get("ws") and time.time() - self.ws_alive_ts <= 10 and age <= 60:
            return b
        return None

    def accrue_funding(self):
        now = time.time()
        dt = now - self.last_funding_ts
        self.last_funding_ts = now
        if dt > S.GAP_THRESHOLD_SEC:
            # v0.2: funding over an unmonitored stretch is unknown; don't extrapolate the current rate
            if self.open_positions("PERPS"):
                self.log("PERPS", "risk", "-", "WARN", f"funding not accrued for {dt:.0f}s gap (rate unknown for that window)")
            return
        for p in self.open_positions("PERPS"):
            f = (self.ctx.get(p["symbol"]) or {}).get("funding")
            if f is None:
                continue
            d = 1 if p["side"] == "long" else -1
            if not health.mark_reliable(p)[0]:
                continue
            pay = d * f * p["last_mark"] * p["qty"] * dt / 3600
            self.cash -= pay
            self.con.execute("UPDATE positions SET funding_paid=funding_paid+?, realized_pnl=realized_pnl-? WHERE id=?",
                             (pay, pay, p["id"]))

    async def perps_exits(self):
        for p in self.open_positions("PERPS"):
            b = self.fresh_book(p["symbol"])
            if not b:
                if p.get("price_state") != "UNRELIABLE":
                    self.con.execute("UPDATE positions SET price_state='UNRELIABLE' WHERE id=?", (p["id"],))
                    self.log("PERPS", "exits", p["symbol"], "DEGRADED",
                             "unreliable price: book stale/unknown; exit rules NOT evaluated, last mark kept as stale")
                continue
            mark = (b["bids"][0][0] + b["asks"][0][0]) / 2
            if p.get("price_state") == "UNRELIABLE":
                self.log("PERPS", "exits", p["symbol"], "RECOVER", f"reliable price restored (mid {mark:.6g})")
            action, q, reason, upd = exits.evaluate(p, mark)
            upd.update(mark_ts=time.time(), mark_source="hyperliquid book mid", price_state="OK")
            self.con.execute("UPDATE positions SET " + ",".join(f"{k}=?" for k in upd) + " WHERE id=?",
                             (*upd.values(), p["id"]))
            if action:
                p.update(upd)
                f = executor.perps_fill(b, "sell" if p["side"] == "long" else "buy", qty=q)
                if f is None:
                    self.log("PERPS", "exits", p["symbol"], "SKIP", f"{reason} but book too thin to fill; retry next tick")
                    continue
                self.reduce(p, f, reason, action == "close")

    def perps_consider(self, coin):
        b, c, ctx = self.fresh_book(coin), self.candles.get(coin), self.ctx.get(coin)
        if ctx and time.time() - ctx["ts"] > S.PERPS_MAX_CTX_AGE_SEC:
            ctx = None   # stale funding = unknown
        mid = (b["bids"][0][0] + b["asks"][0][0]) / 2 if b else None
        now = time.time()
        m = sniffer.perps_metrics(c, mid, now)
        flag = sniffer.perps_flag(m)
        if now - self.last_scan_log.get(coin, 0) >= 60:
            self.last_scan_log[coin] = now
            if m is None:
                why = []
                if not b:
                    why.append("book stale/missing")
                issue = sniffer.history_issue(c, now)
                if issue:
                    why.append(issue)
                self.log("PERPS", "sniffer", coin, "SKIP", "data stale/unknown: " + ("; ".join(why) or "unknown"))
            else:
                fnd = ctx.get("funding") if ctx else None
                self.log("PERPS", "sniffer", coin, "SCAN",
                         f"mid {mid:.6g}, 5m {m['ret5m']:+.3%}, 1m vol {'unknown' if m['vol_x'] is None else f"{m['vol_x']:.2f}x"}, "
                         f"funding {'unknown' if fnd is None else f'{fnd:.5%}/h'} -> {flag or 'no flag'}", m)
        if not flag or any(p["symbol"] == coin for p in self.open_positions()):
            return
        if now < self.cooldown.get(coin, 0):
            return
        self.cooldown[coin] = now + 60 * S.PERPS_COOLDOWN_MIN   # one decision per flag window
        fnd = ctx.get("funding") if ctx else None
        fnd_txt = "unknown" if fnd is None else f"{fnd:.5%}/h"
        self.log("PERPS", "sniffer", coin, "FLAG", f"{flag} (mid {mid:.6g}, funding {fnd_txt})", m)
        v = scorer.perps_vote(m, b, ctx or {})
        eq, bad = self.equity_reliable()
        if eq is None:
            self.log("PERPS", "risk", coin, "SKIP", f"{flag}; DEGRADED: equity unknown ({bad})")
            return
        size = risk.position_size_usd(eq, self.cash)
        ok, reason, facts = gatekeeper.perps_gate(b, ctx, v["side"], size)
        if not ok:
            self.log("PERPS", "gatekeeper", coin, "REJECT", f"{flag}; {reason}", facts)
            return
        f = executor.perps_fill(b, "buy" if v["side"] == "long" else "sell", usd=size)
        if f is None:
            self.log("PERPS", "executor", coin, "SKIP", "book too thin for size")
            return
        edge, gross, cost = scorer.perps_edge_bps(m, v["n"], v["spread_bps"], f["slip"] * 1e4)
        votes = ",".join(k for k, ok_ in v["votes"].items() if ok_) or "none"
        if v["n"] < S.PERPS_MIN_VOTES:
            self.log("PERPS", "scorer", coin, "SKIP",
                     f"{flag}; {v['side']} votes {v['n']}/5 ({votes}) < {S.PERPS_MIN_VOTES}", {**v, "edge": edge})
            return
        if edge < S.PERPS_MIN_EDGE_BPS:
            self.log("PERPS", "scorer", coin, "SKIP",
                     f"{flag}; edge {edge:.1f}bps (gross {gross:.1f} - costs {cost:.1f}) < {S.PERPS_MIN_EDGE_BPS}", v)
            return
        self.try_open("PERPS", coin, v["side"], f,
                      why=f"{flag}; votes {v['n']}/5 ({votes}); edge {edge:.1f}bps after costs; {reason}")

    # ---------- memes sleeve ----------
    async def meme_loop(self):
        await self.sleep(3)
        while not self.stop.is_set():
            try:
                await self.meme_tick()
            except Exception as e:
                self.log("MEMES", "desk", "-", "ERROR", f"tick failed, skipping: {type(e).__name__}: {e}")
            await self.sleep(S.MEME_POLL_SEC)

    def _cached_list(self, key, fetched, attempted):
        """If we fetched this tick, store on success. Otherwise (or on failure) reuse cache."""
        if attempted and fetched is not None:
            self.jup_cache[key] = (time.time(), fetched)
            return fetched, "live"
        ts, data = self.jup_cache.get(key, (0, None))
        # v0.2: a cached list may only drive decisions while younger than MEME_MAX_DATA_AGE_SEC
        if data is not None and time.time() - ts <= min(S.MEME_CACHE_SEC, S.MEME_MAX_DATA_AGE_SEC):
            return data, f"cached {int(time.time() - ts)}s"
        return None, "FAILED"

    async def meme_tick(self):
        # Jupiter lite 429s if we hit recent+trending every tick. Alternate, reuse last-good lists,
        # and always add GeckoTerminal trending so the 10m-72h window isn't empty when the only
        # live Jupiter list is /tokens/v2/recent (those pools are almost always <10m old).
        want_recent = (self.jup_turn % 2 == 0)
        self.jup_turn += 1
        fetched_rec = await feeds.jup_recent(self.http) if want_recent else None
        fetched_trd = await feeds.jup_trending(self.http, "5m", 50) if not want_recent else None
        rec, rec_src = self._cached_list("recent", fetched_rec, want_recent)
        trd, trd_src = self._cached_list("trending", fetched_trd, not want_recent)
        gecko = await feeds.gecko_pools(self.http, "trending_pools")
        toks = {}
        for src, batch in ((rec_src, rec), (trd_src, trd), ("gecko", gecko or [])):
            for t in batch or []:
                if t.get("id") and t["id"] not in toks:
                    toks[t["id"]] = t
                elif t.get("id") and not (toks[t["id"]].get("audit") or {}) and (t.get("audit") or {}):
                    toks[t["id"]] = t   # prefer a record that already has audit
        if rec is None and trd is None and not gecko:
            self.log("MEMES", "sniffer", "-", "SKIP",
                     "all token feeds failed/rate-limited (Jupiter + Gecko); no guesses this round")
            return
        held = {p["mint"] for p in self.open_positions("MEMES")}
        reasons, flagged = {}, []
        for mint, t in toks.items():
            if mint in held or time.time() < self.cooldown.get(mint, 0):
                continue
            why, m, skip = sniffer.meme_flag(t)
            if why:
                flagged.append((t, why, m))
            else:
                key = skip.split("(")[0].split("$")[0].strip()
                reasons[key] = reasons.get(key, 0) + 1
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1]))
        self.log("MEMES", "sniffer", "-", "SCAN",
                 f"{len(toks)} tokens (recent {len(rec or [])} {rec_src}, trending {len(trd or [])} {trd_src}, "
                 f"gecko {len(gecko or [])}{' FAILED' if gecko is None else ''}), "
                 f"{len(flagged)} flagged; skipped: {summary or 'none'}")
        if not flagged:
            return
        pairs = await feeds.dex_pairs(self.http, [t["id"] for t, _, _ in flagged]) or {}
        for t, why, m in flagged[:10]:
            mint, sym = t["id"], (t.get("symbol") or "?")[:10]
            self.cooldown[mint] = time.time() + 60 * S.MEME_COOLDOWN_MIN
            self.log("MEMES", "sniffer", sym, "FLAG", f"{why} [{mint}]", {"mint": mint, **m})
            if not (t.get("audit") or {}).get("mintAuthorityDisabled"):
                rich = await feeds.jup_token(self.http, mint)
                if rich:
                    t = {**t, **{k: rich[k] for k in rich if k != "id"}}
            pair = pairs.get(mint)
            ok, reason, facts = gatekeeper.meme_gate(t, pair, None)
            if not ok and reason.startswith("on-chain"):   # only spend RPC calls when all else passed
                chain = await feeds.rpc_safety(self.http, mint)
                ok, reason, facts = gatekeeper.meme_gate(t, pair, chain)
            if not ok:
                self.log("MEMES", "gatekeeper", sym, "REJECT", reason, facts)
                continue
            score, parts = scorer.meme_score(t, pair, m["spike_x"])
            if score < S.MEME_GATE_THRESHOLD:
                self.log("MEMES", "scorer", sym, "SKIP", f"gate score {score:.2f} < {S.MEME_GATE_THRESHOLD} {parts}", parts)
                continue
            async with self.lock:
                eq, bad = self.equity_reliable()
                if eq is None:
                    self.log("MEMES", "risk", sym, "SKIP", f"DEGRADED: equity unknown ({bad})")
                    continue
                size = risk.position_size_usd(eq, self.cash)
                ref = t.get("usdPrice")
                if not ref or size < S.MIN_TRADE_USD:
                    self.log("MEMES", "executor", sym, "SKIP", "price unknown or no free cash")
                    continue
                f = await executor.meme_buy(self.http, mint, t.get("decimals") or 6, size, ref)
                if f is None:
                    self.log("MEMES", "executor", sym, "SKIP", "Jupiter quote failed; no fill guessed")
                    continue
                self.try_open("MEMES", sym, "long", f, mint=mint, decimals=t.get("decimals") or 6,
                              why=f"{why}; gate {score:.2f}; {reason}")

    async def meme_exit_loop(self):
        while not self.stop.is_set():
            try:
                ps = self.open_positions("MEMES")
                if ps:
                    pairs = await feeds.dex_pairs(self.http, [p["mint"] for p in ps])
                    async with self.lock:
                        for p in self.open_positions("MEMES"):
                            px = float(((pairs or {}).get(p["mint"]) or {}).get("priceUsd") or 0) or None
                            if px is None:
                                if p.get("price_state") != "UNRELIABLE":
                                    self.con.execute("UPDATE positions SET price_state='UNRELIABLE' WHERE id=?", (p["id"],))
                                    self.log("MEMES", "exits", p["symbol"], "DEGRADED",
                                             "unreliable price: DexScreener failed; exit rules NOT evaluated")
                                continue
                            action, q, reason, upd = exits.evaluate(p, px)
                            upd.update(mark_ts=time.time(), mark_source="dexscreener priceUsd", price_state="OK")
                            self.con.execute("UPDATE positions SET " + ",".join(f"{k}=?" for k in upd) + " WHERE id=?",
                                             (*upd.values(), p["id"]))
                            if action:
                                p.update(upd)
                                f = await executor.meme_sell(self.http, p["mint"], p["decimals"], q, px)
                                if f is None:
                                    self.log("MEMES", "exits", p["symbol"], "SKIP", f"{reason} but sell quote failed; retry")
                                    continue
                                self.reduce(p, f, reason, action == "close")
            except Exception as e:
                self.log("MEMES", "exits", "-", "ERROR", f"{type(e).__name__}: {e}")
            await self.sleep(S.MEME_EXIT_POLL_SEC)

    # ---------- desk ----------
    async def desk_loop(self):
        last_eq_log = 0
        while not self.stop.is_set():
            async with self.lock:
                eq, bad = self.equity_reliable()
                if eq is not None:
                    # only reliable valuations are stored as equity; the kill switch is judged on them only
                    db.set_state(self.con, "equity", {"ts": time.time(), "equity": eq, "cash": self.cash, "reliable": True})
                    if risk.update_daily(self.rs, eq, self.today()):
                        self.log("DESK", "risk", "-", "KILL", f"KILL SWITCH: {self.rs['kill_reason']}; flattening all")
                        await self.flatten("kill switch")
                else:
                    prev = db.get_state(self.con, "equity") or {}
                    db.set_state(self.con, "equity", {**prev, "cash": self.cash, "reliable": False, "degraded": bad,
                                                      "checked_ts": time.time()})
                self.save()
                if time.time() - last_eq_log >= 300:
                    last_eq_log = time.time()
                    eq_txt = f"${eq:.2f}" if eq is not None else f"unknown (DEGRADED: {bad})"
                    self.log("DESK", "desk", "-", "EQUITY",
                             f"equity {eq_txt}, cash ${self.cash:.2f}, open {len(self.open_positions())}, "
                             f"kill={self.rs['kill_switch']}, streak={self.rs['loss_streak']}")
            await self.sleep(S.STATUS_EVERY_SEC)

    async def flatten(self, why):
        for p in self.open_positions():
            if p["sleeve"] == "PERPS":
                b = self.fresh_book(p["symbol"])
                f = executor.perps_fill(b, "sell" if p["side"] == "long" else "buy", qty=p["qty"]) if b else None
            else:
                f = await executor.meme_sell(self.http, p["mint"], p["decimals"], p["qty"], p["last_mark"])
            if f:
                self.reduce(p, f, why, True)
            else:
                self.log(p["sleeve"], "risk", p["symbol"], "ERROR", f"could not price flatten for {why}; retry next loop")

    # ---------- monitoring continuity ----------
    def on_gap(self, gap, where):
        """After any gap: drop all market state so nothing pre-gap drives a decision."""
        self.books.clear()
        self.ctx.clear()
        self.candles.clear()
        self.last_candle_fetch.clear()
        self.last_funding_ts = time.time()
        for p in self.open_positions():
            self.con.execute("UPDATE positions SET price_state='UNRELIABLE' WHERE id=?", (p["id"],))
        aff = [f"{p['symbol']}#{p['id']}" for p in self.open_positions()]
        self.log("DESK", "monitor", "-", "GAP",
                 f"{where}: unmonitored {gap['duration_s'] / 60:.1f} min "
                 f"({datetime.datetime.fromtimestamp(gap['start_ts']).astimezone():%H:%M:%S} -> "
                 f"{datetime.datetime.fromtimestamp(gap['end_ts']).astimezone():%H:%M:%S %Z}); {gap['reason']}; "
                 f"market data reset; open positions flagged: {', '.join(aff) or 'none'}", gap)

    async def monitor_loop(self):
        while not self.stop.is_set():
            gap = self.monitor.tick()
            if gap:
                async with self.lock:
                    self.on_gap(gap, "runtime")
            await self.sleep(S.HEARTBEAT_SEC)

    def recover(self):
        """Startup: rebuild pre-v0.2 gaps, register the run, log what was reloaded and any integrity issues."""
        for g in self.monitor.reconstruct():
            self.log("DESK", "monitor", "-", "GAP", f"reconstructed: {g['duration_s'] / 60:.1f} min unmonitored "
                     f"({datetime.datetime.fromtimestamp(g['start_ts']).astimezone():%m-%d %H:%M} -> "
                     f"{datetime.datetime.fromtimestamp(g['end_ts']).astimezone():%m-%d %H:%M %Z})", g)
        gap = self.monitor.start()
        if gap:
            self.on_gap(gap, "startup")
        else:
            self.monitor.recompute_position_gaps()
            for p in self.open_positions():
                self.con.execute("UPDATE positions SET price_state='UNRELIABLE' WHERE id=?", (p["id"],))
        for p in self.open_positions():
            self.log(p["sleeve"], "desk", p["symbol"], "RECOVER",
                     f"reloaded open {p['side']} #{p['id']}: qty {p['qty']:.6g} @ {p['entry_price']:.6g}, stop {p['stop_price']:.6g}, "
                     f"unmonitored {(p['monitoring_gap_s'] or 0) / 60:.0f} min so far; price UNRELIABLE until a fresh book arrives")
        issues = integrity.check(self.con, cash=self.cash)
        errs = [i for i in issues if i["level"] == "error"]
        self.log("DESK", "integrity", "-", "CHECK" if not errs else "ERROR",
                 f"{len(errs)} errors, {len(issues) - len(errs)} warnings" +
                 (": " + "; ".join(f"#{i['position_id']} {i['code']}" for i in issues[:6]) if issues else ""),
                 {"issues": issues})

    async def sleep(self, sec):
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=sec)
        except asyncio.TimeoutError:
            pass

    async def run(self):
        await self.http.start()
        loop = asyncio.get_running_loop()
        def on_signal(name):
            self.stop_reason = f"graceful ({name})"
            self.stop.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, on_signal, sig.name)
        with open("kai-desk.pid", "w") as f:
            f.write(str(os.getpid()))
        self.log("DESK", "desk", "-", "START", f"Kai Desk v{S.VERSION} started in {S.MODE} mode; cash ${self.cash:.2f}, "
                 f"{len(self.open_positions())} open positions in db")
        self.recover()
        try:
            await asyncio.gather(feeds.hl_ws_stream(self.http, self, self.stop), self.perps_loop(), self.meme_loop(),
                                 self.meme_exit_loop(), self.desk_loop(), self.monitor_loop())
        except BaseException as e:
            self.stop_reason = self.stop_reason or f"exception: {type(e).__name__}: {e}"[:200]
            raise
        finally:
            self.monitor.stop(self.stop_reason or "graceful (loops ended)")
            self.log("DESK", "desk", "-", "STOP", f"stopped ({self.stop_reason or 'loops ended'}); cash ${self.cash:.2f}")
            await self.http.close()
            try:
                os.remove("kai-desk.pid")
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    asyncio.run(Desk().run())
