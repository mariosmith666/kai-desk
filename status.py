"""Print desk status (v0.2): state label, separated P&L, positions with gap flags, feeds, uptime, last log lines."""
import os, sqlite3
os.chdir(os.path.dirname(os.path.abspath(__file__)))
import settings as S, db, report

con = sqlite3.connect(f"file:{S.DB_PATH}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
r = report.snapshot(con)
m = lambda x: "unknown" if x is None else f"${x:,.2f}"
sm = lambda x: "unknown" if x is None else f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"
print(f"MODE: {S.MODE}   version {S.VERSION}   process: {'running pid ' + r['pid'] if r['running'] else 'stopped'}"
      f"   heartbeat: {'none' if r['heartbeat_age_s'] is None else str(r['heartbeat_age_s']) + 's ago'}")
print(f"STATE: {r['bot_state_label']}")
print(f"Equity: {m(r['equity'])}" + (f" ({r['equity_note']}; last reliable {m(r['last_reliable_equity'])} at {r['last_reliable_equity_et']})"
                                     if r['equity'] is None else "") + f"   start {m(r['start'])}   cash {m(r['cash'])}")
print(f"Realized P&L: {sm(r['realized_pnl_usd'])}  (closed trades {sm(r['realized_closed_trades_usd'])}, "
      f"fees/funding/partials on open positions {sm(r['realized_on_open_positions_usd'])})")
print(f"Unrealized P&L (open, reliable marks only): {sm(r['unrealized_pnl_usd'])}")
wr = "n/a" if r["win_rate"] is None else f"{r['win_rate']:.0%}"
print(f"Closed trades: {r['closed_trades']}  wins {r['wins']}  losses {r['losses']}  win rate {wr}")
print(f"Risk: kill_switch={r['kill_switch']}  loss_streak={r['loss_streak']}  paused={'yes' if r['paused'] else 'no'}")
u = r["uptime"]
if u["uptime_pct"] is not None:
    print(f"Monitoring: uptime {u['uptime_pct']:.1f}%  ({u['uptime_s'] / 3600:.2f} h up, {u['downtime_s'] / 3600:.2f} h down "
          f"of {u['window_s'] / 3600:.2f} h since {report.et(u['window_start'])}; {u['gaps']} gaps"
          + (f"; ONGOING gap {u['ongoing_gap_s'] / 60:.0f} min" if u["ongoing_gap_s"] else "") + ")")
print(f"\nOpen positions ({r['open_count']}):")
for p in r["open_positions"]:
    mk = f"mark {p['mark']:.6g} unrealized {sm(p['unrealized_pnl_usd'])} ({p['pnl_pct']:+.2%})" if p["mark_reliable"] \
        else f"mark UNRELIABLE ({p['mark_note']}; last seen {p['last_mark_seen']:.6g} at {p['last_mark_et']})"
    print(f"  #{p['id']} {p['sleeve']} {p['symbol']} {p['side']} qty {p['qty']:.6g} entry {p['entry']:.6g} stop {p['stop']:.6g} | {mk}")
    print(f"      opened {p['opened_et']}; unmonitored {p['monitoring_gap_min']} min over {p['gap_count']} gaps; flags {p['flags'] or '-'}")
print("\nRecorded monitoring gaps:")
for g in r["gaps"]:
    print(f"  {g['start_et']} -> {g['end_et']}  {g['duration_min']} min  [{g['detected_by']}] {g['reason']}")
print("\nFeeds:")
for f in r["feeds"]:
    print(f"  {f['name']:<12} {f['state']:<13} {f['detail']:<42} 429s {f['rate_limited']:<3} err {f['err']}")
if r["warnings"]:
    print("\nData-quality warnings:")
    for w in r["warnings"]:
        print("  - " + w)
print("\nLast 10 log lines:")
if os.path.exists(S.LOG_PATH):
    for line in open(S.LOG_PATH).readlines()[-10:]:
        print("  " + line.rstrip())
