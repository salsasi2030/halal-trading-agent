import datetime as dt
import math

from agent.copy_bt import (Book, Market, Series, run_clenow, run_dual_momentum, run_ma_cross,
                           run_momentum_12_1, schedule, summary)
from agent.indicators import Bar


def series(closes, d0=dt.date(2020, 1, 1)):
    """شموع أيام عمل متتالية: الافتتاح = إغلاق الأمس."""
    rows, d, prev = [], d0, closes[0]
    for c in closes:
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        rows.append((d.isoformat(), Bar(prev, max(prev, c) * 1.005, min(prev, c) * 0.995, c, 1e6)))
        prev = c
        d += dt.timedelta(days=1)
    return Series(rows)


def grow(n, rate, start=100.0):
    return [start * (1 + rate) ** k for k in range(n)]


def test_clenow_score_matches_exponential_trend():
    x = series(grow(120, 0.001))
    sc = x.clenow(90, 120)
    assert math.isclose(sc, math.exp(math.log(1.001) * 252) - 1, rel_tol=1e-6)
    assert series(grow(120, -0.001)).clenow(90, 120) < 0


def test_sma_and_atr_use_only_past_bars():
    x = series([10, 11, 12, 13, 1000])
    assert x.sma(3, 4) == 12          # الشمعة الأخيرة (1000) لم تكتمل بعد
    assert x.atr(2, 4) > 0


def test_book_costs_are_charged_both_ways():
    b = Book("t", 1000.0, 0.0005)
    assert b.buy("A", "2020-01-02", 10.0, 100.0)
    b.sell("A", "2020-01-03", 11.0, "x")
    t = b.trades[0]
    assert math.isclose(b.cash - 1000.0, t.pnl, rel_tol=1e-9)
    assert t.pnl < (11 - 10) * 10          # أقل من ربح بدون تكلفة


def test_weekly_schedule_picks_wednesday_or_later():
    days = [(dt.date(2024, 1, 1) + dt.timedelta(days=k)).isoformat() for k in range(14)]
    picks = sorted(schedule(days, "week"))
    assert [dt.date.fromisoformat(d).weekday() for d in picks] == [2, 2]


def _market(spy_rate):
    n = 400
    data = {
        "SPY": series(grow(n, spy_rate)),
        "UP": series(grow(n, 0.002)),
        "FLAT": series([100 + (k % 2) * 0.1 for k in range(n)]),
        "DOWN": series(grow(n, -0.001)),
    }
    return Market(data, "SPY", ["UP", "FLAT", "DOWN"])


def test_clenow_buys_the_strongest_trend_in_a_bull_market():
    m = _market(0.0005)
    book = run_clenow(m, m.cal[260], 1000.0, name="c", top_pct=0.34)
    assert book.trades and {t.symbol for t in book.trades} == {"UP"}


def test_clenow_does_not_buy_when_market_is_below_200_day_average():
    m = _market(-0.0005)
    book = run_clenow(m, m.cal[260], 1000.0, name="c", top_pct=0.34)
    assert not book.trades


def test_momentum_12_1_holds_the_winner():
    m = _market(0.0005)
    book = run_momentum_12_1(m, m.cal[260], 1000.0, name="m", top=1)
    assert {t.symbol for t in book.trades} == {"UP"}


def test_ma_cross_buys_golden_cross_and_sells_death_cross():
    closes = grow(80, -0.004) + grow(80, 0.006, start=100 * 0.996 ** 80) + grow(80, -0.006, start=100 * 0.996 ** 80 * 1.006 ** 80)
    data = {"SPY": series(grow(len(closes), 0.0005)), "X": series(closes)}
    m = Market(data, "SPY", ["X"])
    book = run_ma_cross(m, m.cal[60], 1000.0, name="x")
    reasons = [t.reason for t in book.trades]
    assert "تقاطع هابط" in reasons


def test_dual_momentum_switches_to_sukuk_when_stocks_are_weaker():
    n = 600
    spus = grow(300, 0.002) + grow(300, -0.002, start=100 * 1.002 ** 300)
    data = {"SPUS": series(spus), "GLD": series(grow(n, -0.0002)), "SPSK": series(grow(n, 0.0001))}
    book = run_dual_momentum(data, ["SPUS", "GLD"], "SPSK", 1000.0, "dm")
    held = [t.symbol for t in book.trades]
    assert held[0] == "SPUS" and "SPSK" in held


def test_summary_pass_flag_needs_trades_and_both_halves():
    b = Book("s", 1000.0, 0.0)
    for k in range(10):
        b.buy("A", f"2020-01-{k + 10:02d}", 10.0, 10.0)
        b.sell("A", f"2020-01-{k + 10:02d}", 11.0, "x")
    b.curve = [("2020-01-01", 1000.0), ("2021-01-01", b.cash)]
    s = summary(b, 1000.0)
    assert s["n"] == 10 and not s["ok"]          # كلها رابحة لكن الصفقات أقل من 200
