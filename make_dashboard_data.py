"""v0.2. Build a read-only snapshot of the paper bot for the phone dashboard Page.
Reads db.sqlite + night.log only. Missing values are 'unknown'. Prints JSON (also writes dashboard_data.json)."""
import json, os, re, sqlite3, time, datetime
from collections import Counter
os.chdir(os.path.dirname(os.path.abspath(__file__)))
import settings as S

def et(ts):
    return datetime.datetime.fromtimestamp(ts).astimezone().strftime("%b %-d, %-I:%M %p %Z") if ts else "unknown"

con = sqlite3.connect(f"file:{S.DB_PATH}?mode=ro", uri=True); con.row_factory = sqlite3.Row
def state(k):
    r = con.execute("SELECT value FROM state WHERE key=?", (k,)).fetchone()
    return json.loads(r["value"]) if r else None

import report
now = time.time()
snap = report.snapshot(con, now)
rs = state("risk") or {}
equity = snap["equity"]                                   # None unless every open mark is reliable
day_start = rs.get("day_start_equity")
def norm(r):
    r = re.sub(r"\{.*\}", "", r); r = re.sub(r"\[.*?\]", "", r)
    r = re.sub(r"\$[\d,\.]+", "$X", r); r = re.sub(r"[-+]?\d+(\.\d+)?(%|x|bps|m|h|s)?", "N", r)
    return r.split(";")[-1].strip()[:70]
reasons = Counter()
for e in con.execute("SELECT reason FROM events WHERE decision IN ('SKIP','REJECT') AND agent NOT IN ('exits')"):
    reasons[norm(e["reason"])] += 1
def last(agent):
    r = con.execute("SELECT ts,sleeve,symbol,decision,reason FROM events WHERE agent=? ORDER BY id DESC LIMIT 1", (agent,)).fetchone()
    return f"{et(r['ts'])}: {r['sleeve']} {r['symbol']} {r['decision']} - {r['reason'][:110]}" if r else "no activity yet"
agents = ("sniffer", "gatekeeper", "scorer", "risk", "executor", "exits", "monitor", "integrity")
counts = {a: con.execute("SELECT COUNT(*) FROM events WHERE agent=?", (a,)).fetchone()[0] for a in agents}
lines = open(S.LOG_PATH).read().splitlines()[-20:][::-1] if os.path.exists(S.LOG_PATH) else []
first = con.execute("SELECT MIN(started_ts) FROM runs WHERE id=(SELECT MAX(id) FROM runs)").fetchone()[0] \
    or con.execute("SELECT MIN(ts) FROM events").fetchone()[0]
out = dict(snap)
out.update({
    # legacy keys (read by /workspace/kai-desk-alerts/fire.py); semantics now honest:
    "equity_as_of_et": snap["snapshot_et"] if equity is not None else "unknown (no reliable price)",
    "vs_start": (equity - snap["start"]) if equity is not None else None,
    "today_change": (equity - day_start) if equity is not None and day_start else None,
    "trades": snap["closed_trades"],          # closed trades only
    "realized": snap["realized_closed_trades_usd"],
    "open": snap["open_positions"],           # pnl_usd here is UNREALIZED, None if mark unreliable
    "run_started_et": et(first),
    "reasons": reasons.most_common(8),
    "agents": {a: {"count": counts[a], "last": last(a)} for a in agents},
    "log": lines,
    "pnl_labels": {"realized_pnl_usd": "realized (closed trades + fees/funding/partials already booked)",
                   "unrealized_pnl_usd": "unrealized, open positions at reliable marks only; null = unknown"},
})
json.dump(out, open("dashboard_data.json", "w"), indent=1, default=str)
print(json.dumps(out, indent=1, default=str))
