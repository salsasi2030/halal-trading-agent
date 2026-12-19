from array import array

from agent import config
from agent import dt_backtest as bt

CTX = {"atr": 2.0, "sma20": 95.0, "prev_close": 100.0}


def day_array(bars):
    """bars: قائمة (o,h,l,c,v) تبدأ 9:30 كل 5 دقائق."""
    a = array("f")
    for i, (o, h, l, c, v) in enumerate(bars):
        a.extend((bt.OPEN_MIN + 5 * i, o, h, l, c, v))
    return a


def flat(n, p=100.0, v=1000):
    return [(p, p + 0.3, p - 0.3, p, v) for _ in range(n)]


def spy_day(n=78):
    return day_array([(600 + i * .1, 600.5 + i * .1, 599.8 + i * .1, 600.3 + i * .1, 1e5) for i in range(n)])


def orb_day(after):
    """نطاق افتتاح 100-101، ثم اختراق بحجم عند الشمعة 5 (9:55)، ثم ما بعده."""
    bars = [(100, 101, 99.8, 100.5, 1000)] * 3 + [(100.5, 101, 100.3, 100.8, 1000),
                                                 (100.8, 102.1, 100.7, 102.0, 3000)]
    return day_array(bars + after)


def run(days_data, ctx=CTX):
    days = sorted(days_data["SPY"])
    ctx_by_day = {d: {"AAA": ctx, "SPY": {"atr": 5, "sma20": 590, "prev_close": 600}} for d in days}
    return bt.simulate(days_data, ctx_by_day, days, {"AAA"})


def test_orb_trade_hits_target():
    after = [(102.0, 102.3, 101.9, 102.2, 1000)] + [(102.2, 104.0, 102.1, 103.8, 1000)] + flat(66, 103.8)
    res = run({"SPY": {"2026-01-05": spy_day()}, "AAA": {"2026-01-05": orb_day(after)}})
    assert res.trades and res.trades[0].setup == "اختراق الافتتاح"
    assert res.trades[0].reason == "الهدف" and res.trades[0].pnl > 0
    t = res.trades[0]
    assert abs(t.entry * t.qty - config.DT_POSITION_USD) < 0.01      # حجم الصفقة 40$


def test_stop_loss_and_no_reentry_same_day():
    after = [(102.0, 102.1, 99.0, 99.2, 1000)] + [(99.2, 99.5, 99.0, 99.3, 1000)] + flat(66, 99.3)
    res = run({"SPY": {"2026-01-05": spy_day()}, "AAA": {"2026-01-05": orb_day(after)}})
    stops = [t for t in res.trades if "وقف" in t.reason]
    assert len(stops) == 1 and stops[0].pnl < 0
    assert sum(1 for t in res.trades if t.symbol == "AAA") == 1      # لا عودة بعد الوقف


def test_gap_below_stop_overnight_and_time_stop():
    after = flat(68, 102.0)
    d2 = day_array([(95.0, 95.5, 94.5, 95.2, 1000)] + flat(77, 95.2))   # فجوة هبوط في اليوم التالي
    res = run({"SPY": {"2026-01-05": spy_day(), "2026-01-06": spy_day()},
               "AAA": {"2026-01-05": orb_day(after), "2026-01-06": d2}})
    t = [x for x in res.trades if x.symbol == "AAA"][0]
    assert t.reason == "فجوة تحت الوقف" and abs(t.exit - 95.0 * (1 - bt.SLIPPAGE)) < 1e-3


def test_eod_exit_variant(monkeypatch):
    monkeypatch.setattr(config, "DT_EOD_EXIT", True)
    after = flat(73, 102.0)                                        # يوم كامل حتى 15:55
    res = run({"SPY": {"2026-01-05": spy_day()}, "AAA": {"2026-01-05": orb_day(after)}})
    assert res.trades[0].reason == "إغلاق آخر الجلسة"


def test_variants_restore_config_and_report():
    after = [(102.0, 102.3, 101.9, 102.2, 1000)] + [(102.2, 104.0, 102.1, 103.8, 1000)] + flat(66, 103.8)
    data = {"SPY": {"2026-01-05": spy_day()}, "AAA": {"2026-01-05": orb_day(after)}}
    days = ["2026-01-05"]
    ctx_by_day = {"2026-01-05": {"AAA": CTX, "SPY": {"atr": 5, "sma20": 590, "prev_close": 600}}}
    before = (config.DT_ENABLE_ORB, config.DT_TARGET_ATR, config.DT_EOD_EXIT)
    rows = bt.run_variants(data, ctx_by_day, days, {"AAA"}, log=lambda *_: None)
    assert (config.DT_ENABLE_ORB, config.DT_TARGET_ATR, config.DT_EOD_EXIT) == before
    assert len(rows) == len(bt.VARIANTS)
    text = "\n".join(bt.report(rows, days, 2))
    assert "معيار النجاح" in text and "الخلاصة" in text


def test_pass_criterion():
    ok = {"n": 150, "pf": 1.2}
    assert bt.passes(ok, ok, {"n": 300})
    assert not bt.passes(ok, {"n": 150, "pf": 1.05}, {"n": 300})
    assert not bt.passes(ok, ok, {"n": 150})
