"""Monitoring-continuity agent (v0.2): runs, heartbeats, shutdowns and monitoring gaps.

A gap is any period in which the bot was not demonstrably watching the market: the box slept,
the process was frozen/stopped/crashed, or (for pre-v0.2 history) the log went silent.
Gap periods are never reported as monitored. Clocks are injectable for tests.
"""
import json, os, time
import settings as S
import db


def _overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def merged_gaps(con, start=None, end=None):
    rows = sorted((r["start_ts"], r["end_ts"]) for r in con.execute("SELECT start_ts, end_ts FROM gaps"))
    out = []
    for a, b in rows:
        if start is not None:
            a = max(a, start)
        if end is not None:
            b = min(b, end)
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


class Monitor:
    def __init__(self, con, wall=time.time, mono=time.monotonic, pid=None):
        self.con, self.wall, self.mono = con, wall, mono
        self.pid = pid if pid is not None else os.getpid()
        self.run_id = None
        self.last_wall = self.last_mono = None

    # ---------- gaps ----------
    def record_gap(self, start, end, reason, detected_by):
        """Insert a gap unless an existing gap already covers most of it. Returns the gap dict or None."""
        if end - start < 1:
            return None
        for r in self.con.execute("SELECT start_ts, end_ts FROM gaps WHERE end_ts > ? AND start_ts < ?", (start, end)):
            if _overlap(start, end, r["start_ts"], r["end_ts"]) >= 0.5 * (end - start):
                return None
        self.con.execute("INSERT OR IGNORE INTO gaps(start_ts,end_ts,duration_s,reason,detected_by,created_ts)"
                         " VALUES(?,?,?,?,?,?)", (start, end, end - start, reason, detected_by, self.wall()))
        self.recompute_position_gaps()
        return {"start_ts": start, "end_ts": end, "duration_s": end - start, "reason": reason, "detected_by": detected_by}

    def recompute_position_gaps(self):
        """Idempotent: each position's monitoring_gap_s = total overlap of its open life with recorded gaps."""
        now = self.wall()
        gaps = merged_gaps(self.con)
        for p in self.con.execute("SELECT id, sleeve, opened_ts, closed_ts, integrity_flags FROM positions").fetchall():
            if not p["opened_ts"]:
                continue
            end = p["closed_ts"] or now
            secs = n = 0
            for a, b in gaps:
                o = _overlap(p["opened_ts"], end, a, b)
                if o > 0:
                    secs += o
                    n += 1
            flags = set(json.loads(p["integrity_flags"] or "[]"))
            flags = {f for f in flags if not f.startswith("monitoring_gap")}
            if secs > 0:
                flags.add("monitoring_gap")
            if p["sleeve"] == "PERPS" and any(0 <= p["opened_ts"] - b <= S.POST_GAP_ENTRY_WINDOW_SEC for a, b in gaps):
                flags.add("entry_signal_window_spanned_gap")
            self.con.execute("UPDATE positions SET monitoring_gap_s=?, gap_count=?, integrity_flags=? WHERE id=?",
                             (secs, n, json.dumps(sorted(flags)), p["id"]))

    def reconstruct(self):
        """Rebuild gaps for history recorded before v0.2 heartbeats existed, from event timestamps.
        Any silence > RECON_GAP_SEC is treated as unmonitored (conservative)."""
        first_run = self.con.execute("SELECT MIN(started_ts) FROM runs").fetchone()[0]
        q = "SELECT ts FROM events" + (" WHERE ts < ?" if first_run else "") + " ORDER BY ts"
        ts = [r[0] for r in self.con.execute(q, (first_run,) if first_run else ())]
        found = []
        for a, b in zip(ts, ts[1:]):
            if b - a > S.RECON_GAP_SEC:
                g = self.record_gap(a, b, "reconstructed from log silence (pre-v0.2, no heartbeat; likely box sleep or stall)",
                                    "reconstructed_events")
                if g:
                    found.append(g)
        return found

    # ---------- lifecycle ----------
    def start(self):
        """Register this run; detect the gap since the last heartbeat (or last event, pre-v0.2)."""
        now_w = self.wall()
        hb = db.get_state(self.con, "heartbeat")
        prev = self.con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        last_ts = hb["wall"] if hb else self.con.execute("SELECT MAX(ts) FROM events").fetchone()[0]
        gap = None
        if last_ts and now_w - last_ts > S.GAP_THRESHOLD_SEC:
            if prev is None:
                reason = "bot not monitoring before this start (pre-v0.2 run, no shutdown record; likely box sleep)"
            elif prev["ended_ts"]:
                reason = f"bot not running (previous run ended: {prev['end_reason']})"
            else:
                reason = "previous run ended without a shutdown record (crash, kill -9, box restart or sleep)"
            gap = self.record_gap(last_ts, now_w, reason, "startup")
        if prev is not None and not prev["ended_ts"]:
            self.con.execute("UPDATE runs SET ended_ts=?, end_reason=? WHERE id=?",
                             (prev["last_heartbeat_ts"] or last_ts, "unclean (no shutdown record; detected at next start)", prev["id"]))
        cur = self.con.execute("INSERT INTO runs(pid,version,started_ts,last_heartbeat_ts,heartbeats) VALUES(?,?,?,?,0)",
                               (self.pid, S.VERSION, now_w, now_w))
        self.run_id = cur.lastrowid
        self.last_wall, self.last_mono = now_w, self.mono()
        self._write_hb(now_w)
        return gap

    def tick(self):
        """Heartbeat. Returns a gap dict if the wall clock jumped past the threshold since the last tick."""
        w, m = self.wall(), self.mono()
        dw, dm = w - self.last_wall, m - self.last_mono
        gap = None
        if dw > S.GAP_THRESHOLD_SEC:
            if dw - dm > S.CLOCK_DIVERGENCE_SEC:
                reason = (f"host sleep/suspend detected: wall clock advanced {dw:.0f}s but monotonic only {dm:.0f}s")
            else:
                reason = f"process stalled or VM paused: no heartbeat for {dw:.0f}s (monotonic agrees)"
            gap = self.record_gap(self.last_wall, w, reason, "heartbeat")
        elif dw < -S.CLOCK_DIVERGENCE_SEC:
            db.log_decision(self.con, "DESK", "monitor", "-", "WARN", f"wall clock moved backwards {dw:.0f}s")
        elif abs(dw - dm) > S.CLOCK_DIVERGENCE_SEC:
            db.log_decision(self.con, "DESK", "monitor", "-", "WARN",
                            f"wall/monotonic divergence {dw - dm:+.0f}s within one tick (clock adjusted?)")
        self.last_wall, self.last_mono = w, m
        self._write_hb(w)
        return gap

    def stop(self, reason):
        w = self.wall()
        self.con.execute("UPDATE runs SET ended_ts=?, end_reason=?, last_heartbeat_ts=? WHERE id=?",
                         (w, reason, w, self.run_id))
        self._write_hb(w, stopped=True)

    def _write_hb(self, w, stopped=False):
        self.con.execute("UPDATE runs SET last_heartbeat_ts=?, heartbeats=heartbeats+1 WHERE id=?", (w, self.run_id))
        db.set_state(self.con, "heartbeat", {"wall": w, "pid": self.pid, "run_id": self.run_id, "stopped": stopped})


def uptime(con, now=None):
    """Monitoring window = first event/run to now. Downtime = recorded gaps + any ongoing gap
    (process not heartbeating). Returns dict with seconds and % uptime."""
    now = time.time() if now is None else now
    starts = [x for x in (con.execute("SELECT MIN(ts) FROM events").fetchone()[0],
                          con.execute("SELECT MIN(started_ts) FROM runs").fetchone()[0]) if x]
    if not starts:
        return {"window_start": None, "window_s": 0, "downtime_s": 0, "uptime_pct": None, "ongoing_gap_s": 0, "gaps": 0}
    start = min(starts)
    gaps = merged_gaps(con, start, now)
    down = sum(b - a for a, b in gaps)
    hb = db.get_state(con, "heartbeat")
    ongoing = 0.0
    if hb and now - hb["wall"] > S.GAP_THRESHOLD_SEC:
        ongoing = now - hb["wall"]
        down += max(0.0, ongoing - sum(_overlap(hb["wall"], now, a, b) for a, b in gaps))
    window = now - start
    return {"window_start": start, "window_s": window, "downtime_s": down, "uptime_s": window - down,
            "uptime_pct": 100.0 * (window - down) / window if window > 0 else None,
            "ongoing_gap_s": ongoing, "gaps": len(gaps)}
