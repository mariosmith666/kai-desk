import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import settings as S, risk, exits, executor

NOW = time.time()


def base(**kw):
    st = risk.new_state(250.0, "2026-11-27")
    args = dict(equity=250.0, cash=250.0, open_count=0, notional=80.0, entry_price=100.0,
                stop_price=95.0, side="long", est_slippage_pct=0.001, now=NOW)
    args.update(kw)
    return st, args


def test_size_capped_at_35pct():
    assert risk.position_size_usd(250, 250) == 250 * 0.35
    assert risk.position_size_usd(250, 40) == 40          # never more than free cash
    st, a = base(notional=90.0)                           # 36% of equity
    ok, why = risk.check_entry(st, **a)
    assert not ok and "cap" in why
    st, a = base(notional=87.5)
    assert risk.check_entry(st, **a)[0]


def test_stop_required_and_correct_side():
    st, a = base(stop_price=None)
    assert risk.check_entry(st, **a) == (False, "no stop-loss on order")
    st, a = base(stop_price=101.0)
    assert not risk.check_entry(st, **a)[0]
    st, a = base(side="short", stop_price=95.0)
    assert not risk.check_entry(st, **a)[0]
    st, a = base(stop_price=80.0)                         # wider than 5%
    assert not risk.check_entry(st, **a)[0]
    assert abs(risk.stop_price_for(100, "long") - 95) < 1e-9
    assert abs(risk.stop_price_for(100, "short") - 105) < 1e-9


def test_daily_loss_kill_switch():
    st = risk.new_state(250.0, "2026-11-27")
    assert not risk.update_daily(st, 220.0, "2026-11-27")       # -12%: fine
    assert risk.update_daily(st, 212.0, "2026-11-27")           # -15.2%: trips
    assert st["kill_switch"]
    _, a = base()
    ok, why = risk.check_entry(st, **a)
    assert not ok and "kill switch" in why
    risk.update_daily(st, 212.0, "2026-11-28")                  # new day does NOT auto-clear
    assert st["kill_switch"]


def test_max_positions_slippage_and_loss_streak():
    st, a = base(open_count=3)
    assert not risk.check_entry(st, **a)[0]
    st, a = base(est_slippage_pct=0.025)
    assert not risk.check_entry(st, **a)[0]
    st, a = base(est_slippage_pct=None)
    assert not risk.check_entry(st, **a)[0]
    st, a = base()
    for _ in range(2):
        assert not risk.record_close(st, -1.0, NOW)
    assert risk.record_close(st, -1.0, NOW)                     # 3rd loss -> pause
    ok, why = risk.check_entry(st, **a)
    assert not ok and "pause" in why
    a["now"] = NOW + 31 * 60
    assert risk.check_entry(st, **a)[0]


def test_exit_watcher_stop_and_tiers():
    p = dict(side="long", entry_price=100.0, stop_price=95.0, peak_price=100.0, tiers_hit=0, qty=3.0, orig_qty=3.0)
    assert exits.evaluate(p, 96)[0] is None
    act, q, why, upd = exits.evaluate(p, 94.9)
    assert act == "close" and q == 3.0
    act, q, why, upd = exits.evaluate(p, 126)
    assert act == "partial" and abs(q - 1.0) < 1e-9 and upd["stop_price"] == 100.0 and upd["tiers_hit"] == 1
    s = dict(side="short", entry_price=100.0, stop_price=105.0, peak_price=100.0, tiers_hit=0, qty=1, orig_qty=1)
    assert exits.evaluate(s, 105.1)[0] == "close"


def test_book_walk_slippage():
    book = {"bids": [(99.0, 1.0), (98.0, 10.0)], "asks": [(101.0, 1.0), (102.0, 10.0)]}
    f = executor.perps_fill(book, "buy", qty=2.0)
    assert abs(f["price"] - 101.5) < 1e-9 and f["slip"] > 0 and f["fee"] > 0
    assert executor.perps_fill(book, "buy", qty=50.0) is None   # can't fill = no fill
