import datetime as dt
import json

import pytest

from agent import config
from agent import cryptotrade as ct
from agent.indicators import Bar

NOW = dt.datetime(2026, 12, 1, 12, 1, tzinfo=dt.timezone.utc)


def uptrend(n=150, start=90000.0, step=15.0):
    out, p = [], start
    for _ in range(n):
        p += step
        out.append(Bar(p - 5, p + 20, p - 25, p, 10.0))
    return out


def test_pullback_signal():
    bars = uptrend()
    s24 = sum(b.c for b in bars[-24:]) / 24
    bars.append(Bar(s24 + 10, s24 + 60, s24 - 20, s24 + 50, 12.0))   # لمس المتوسط وإغلاق أخضر
    sig = ct.evaluate_crypto("BTC/USD", bars)
    assert sig and sig.setup == "ارتداد للمتوسط"


def test_breakout_signal():
    bars = uptrend()
    hi = max(b.h for b in bars[-24:])
    last = bars[-1].c
    bars.append(Bar(last, hi + 205, last - 5, hi + 200, 40.0))
    sig = ct.evaluate_crypto("ETH/USD", bars)
    assert sig and sig.setup == "اختراق"


def test_no_signal_in_downtrend():
    assert ct.evaluate_crypto("BTC/USD", uptrend(step=-15.0, start=95000)) is None


def test_exits():
    m = ct.cr_meta(100.0, "اختراق", NOW)
    assert m["stop"] == pytest.approx(99.0) and m["target"] == pytest.approx(101.5)
    assert "وقف خسارة" in ct.cr_check_exit(m, 98.9, NOW)[0]
    assert "الهدف" in ct.cr_check_exit(m, 101.6, NOW)[0]
    assert "المدة" in ct.cr_check_exit(m, 100.2, NOW + dt.timedelta(hours=25))[0]
    r, m2 = ct.cr_check_exit(m, 100.8, NOW)
    assert r is None and m2["stop"] == pytest.approx(100.0)
    r, m3 = ct.cr_check_exit(m2, 101.2, NOW)
    assert r is None and m3["stop"] == pytest.approx(101.2 * (1 - config.CR_TRAIL_PCT))


class FakeBroker:
    def __init__(self):
        self.pos, self.orders = {}, []

    def account(self): return {"cash": "90000", "non_marginable_buying_power": "90000"}

    def positions(self):
        return {**self.pos, "AAPL": {"symbol": "AAPL", "qty": "1", "market_value": "200",
                                     "current_price": "200", "avg_entry_price": "190"}}

    def crypto_bars(self, symbols, start):
        bars = uptrend()
        s24 = sum(b.c for b in bars[-24:]) / 24
        bars.append(Bar(s24 + 10, s24 + 60, s24 - 20, s24 + 50, 12.0))
        t0 = NOW - dt.timedelta(minutes=5 * len(bars) + 5)
        ser = [((t0 + dt.timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"), b) for i, b in enumerate(bars)]
        return {s: ser for s in symbols}

    def buy(self, s, n):
        self.orders.append(("buy", s, n))
        return {"id": f"o{len(self.orders)}", "status": "accepted"}

    def close(self, s):
        self.orders.append(("sell", s))
        return {"id": "c", "status": "accepted"}


@pytest.fixture(autouse=True)
def entries_on(monkeypatch):
    monkeypatch.setattr(config, "CR_NEW_ENTRIES", True)   # منطق الدخول يُختبر حتى لو كان موقوفاً في الإعدادات


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "STATE_FILE", tmp_path / "s.json")
    monkeypatch.setattr(ct, "TRADES_CSV", tmp_path / "t.csv")
    return tmp_path


def test_buys_both_coins_and_ignores_stocks(sandbox):
    fb = FakeBroker()
    ct.CryptoTrader(fb).run_once(NOW)
    buys = [o for o in fb.orders if o[0] == "buy"]
    assert {o[1] for o in buys} == {"BTC/USD", "ETH/USD"}
    assert all(o[2] == config.CR_POSITION_USD for o in buys)
    assert not any(o[0] == "sell" for o in fb.orders)          # لا يلمس الأسهم


def test_target_exit_and_cooldown_after_stop(sandbox):
    fb = FakeBroker()
    t = ct.CryptoTrader(fb)
    t.run_once(NOW)
    st = json.loads(ct.STATE_FILE.read_text())
    stop = st["positions"]["BTCUSD"]["stop"]
    entry = st["positions"]["BTCUSD"]["entry"]
    fb.pos = {"BTCUSD": {"symbol": "BTCUSD", "qty": "0.0004", "market_value": "38",
                         "current_price": str(entry), "avg_entry_price": str(entry)}}
    t.run_once(NOW + dt.timedelta(minutes=1))
    fb.pos["BTCUSD"]["current_price"] = str(stop - 1)
    t.run_once(NOW + dt.timedelta(minutes=2))
    assert ("sell", "BTC/USD") in fb.orders
    fb.pos = {}
    fb.orders.clear()
    t.run_once(NOW + dt.timedelta(minutes=6))                  # خلال ساعة التبريد
    assert ("buy", "BTC/USD") not in [o[:2] for o in fb.orders]


def test_no_new_entries_when_paused(sandbox, monkeypatch):
    monkeypatch.setattr(config, "CR_NEW_ENTRIES", False)
    fb = FakeBroker()
    ct.CryptoTrader(fb).run_once(NOW)
    assert not any(o[0] == "buy" for o in fb.orders)
