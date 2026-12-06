# Kai Desk (paper-trading crypto bot, v0.2.0)

A personal learning project: an asyncio Python bot that watches real public crypto market data and **simulates**
trades with fake money (a $250 paper account). **Paper mode only: there is no live-trading code path.** Nothing
signs, sends, swaps or transfers, and no API keys, wallets or exchange accounts are used or needed.

## Status and honesty notes
- Paper trading / simulation only. No real money has ever been at risk and no profit is claimed.
- Built with AI-assisted development (I directed the design and ran/tested it; large parts of the code were
  written with AI coding tools). I am still learning, so treat it as a work in progress, not production software.
- No performance numbers are published here on purpose; a short paper-trading run is not evidence of an edge.

## What it does
Two sleeves in one asyncio process:
- **PERPS**: SOL / ETH / BTC on Hyperliquid (public websocket + REST fallback), 1x, long or short.
- **MEMES**: new Solana tokens (Jupiter token API + DexScreener + Solana public RPC), long only.

Pipeline per candidate: sniffer (flag) -> gatekeeper (safety; unknown = reject) -> scorer (perps 5-check vote +
edge after costs; memes gate score >= 0.72) -> risk (hard rules, kill switch) -> paper executor (real book walk /
real Jupiter quote, fees, slippage) -> exit watcher.

## Stack
Python 3.13, asyncio, aiohttp, SQLite (events/orders/fills/positions/feed status), pytest. All data feeds are
public and keyless.

## How to run
```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/pip install pytest          # only needed for tests
chmod +x run.sh
./run.sh start                         # start in background (paper mode)
./run.sh                               # status (mode, equity, positions, feeds, last log lines)
./run.sh stop
./venv/bin/python -m pytest -q tests
```
Files: `settings.py` (every tunable number), `db.sqlite` (created at runtime), `night.log` (one line per decision,
created at runtime). The kill switch does not auto-clear; to reset it, stop the bot and delete the "risk" row from
the state table (or delete `db.sqlite` to start fresh). `deploy/` has an example systemd unit and setup script for
an Ubuntu server (still paper only).

## Changelog

### 0.2.0 (Nov 28, 2026): reliability and paper-trading integrity
- Version constant `settings.VERSION`.
- Monitoring continuity (`monitor.py`): runs table (start, heartbeats, shutdown reason incl. signals/exceptions),
  10s heartbeats, gap detection on start and every tick (wall-clock jump > 30s; wall vs monotonic divergence
  => host sleep/suspend vs stall). `gaps` table; pre-v0.2 gaps reconstructed from event silence > 150s.
  Open positions get `monitoring_gap_s`, `gap_count`, `integrity_flags`. Gaps are never counted as uptime.
- After any gap all market state (books, candles, funding ctx) is dropped; funding is not extrapolated across gaps.
- BUG FIX: the 5m signal now requires 7 contiguous, current 1m candles. Before, after a sleep the "5m move"
  spanned the whole gap (the two 07:29 Nov 28 shorts were opened on an ~8h move).
- Stale data (`health.py`): feed states OK/STALE/RATE_LIMITED/MISSING/ERROR with 429 counters; positions carry
  `mark_ts`/`price_state`. Stale price => exits are NOT evaluated (state UNRELIABLE, logged), equity unknown,
  no new entries, kill switch judged on reliable equity only. Cached meme lists older than
  MEME_MAX_DATA_AGE_SEC (120s) no longer drive decisions (setting existed but was not enforced).
- Meme gate restored to original v0.1 strictness (Jupiter audit AND on-chain check; BOTH liquidity sources
  >= floor). An Nov 27 23:08 patch had loosened this to "either source"; scorer now scores the same lower liquidity.
- Integrity checker (`integrity.py`): fields, sizes, timestamps, stops, cost basis, entry order/fill match, fee sums,
  realized P&L recompute, cash reconciliation, duplicates, orphans, history gaps. Runs at every start.
- Reporting (`report.py`, `status.py`, `make_dashboard_data.py`): separate realized / unrealized P&L, equity
  (unknown unless all marks reliable), open positions, closed trades, win rate (n/a at 0), data-quality warnings,
  bot state OK/DEGRADED/DOWN, uptime %, gap list. Legacy dashboard keys kept for the alerts routine.
- Tests: 23 new (sleep/wake, restart, stale feeds, 429, missing history, gap-flagged positions, P&L, duplicates,
  corrupted records). No strategy parameter changed.
