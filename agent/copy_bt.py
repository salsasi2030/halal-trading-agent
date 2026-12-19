"""نسخ أشهر الطرق عند الناس واختبارها على التاريخ — قبل أي تشغيل على الحساب.

التشغيل:  python -m agent.copy_bt --years 10
النتيجة:  copy_strategies_report.md

الطرق المنسوخة كما هي (مصادرها في التقرير):
1. Clenow «Stocks on the Move»: أشهر نظام زخم في منتديات QuantConnect وTradingView.
   ترتيب الأسهم بميل الانحدار الأسي لآخر 90 يوماً × R²، والسهم فوق متوسط 100 يوم،
   ولا حركة يومية فوق 15%، والشراء الجديد فقط إذا SPY فوق متوسط 200 يوم،
   وحجم كل سهم = 0.1% من الحساب ÷ ATR(20)، والمراجعة كل أربعاء.
2. نسخة Clenow المبسّطة: أعلى 10 أسهم بأوزان متساوية.
3. التحسين: Clenow + بيع الكل إذا نزل SPY تحت متوسط 200 يوم.
4. الزخم الأكاديمي 12-1 (Jegadeesh & Titman، AQR): كل شهر أعلى 10 أسهم.
5. تقاطع المتوسطين 20/50: الطريقة المنتشرة في دروس X لبناء وكيل Claude مع Alpaca.
العملات: البقاء فوق متوسط 50 يوماً، واختراق 20/10 (Donchian)، مقابل الاحتفاظ.
الصناديق الحلال: الزخم المزدوج (Antonacci) بين SPUS والذهب، والملاذ صكوك SPSK.

الافتراضات:
- الإشارة من شموع الأمس المكتملة، والتنفيذ بسعر افتتاح اليوم.
- تكلفة 0.05% لكل جهة في الأسهم والصناديق (فرق السعر)، و0.25% في العملات (رسوم Alpaca).
- قائمة الأسهم = مكوّنات SPUS الحالية (انحياز بقاء)، لذلك نقارن أيضاً بالاحتفاظ بنفس القائمة.
"""

from __future__ import annotations

import argparse
import datetime as dt
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from .backtest import max_drawdown, stats
from .indicators import Bar

STOCK_COST = 0.0005     # لكل جهة: Alpaca بلا عمولة، نحسب فرق السعر والانزلاق
CRYPTO_COST = 0.0025    # لكل جهة: رسوم Alpaca للعملات + فرق السعر
MAX_WEIGHT = 0.25       # حماية من حالات شاذة في حجم Clenow (نادراً ما تُستخدم)
PASS_TRADES = 200
PASS_PF = 1.1


# ───────── البيانات ─────────

class Series:
    """شموع رمز واحد مع مجاميع تراكمية تجعل المتوسط وATR والانحدار بزمن ثابت."""

    def __init__(self, rows: list[tuple[str, Bar]]):
        self.dates = [d for d, _ in rows]
        self.o = [b.o for _, b in rows]
        self.h = [b.h for _, b in rows]
        self.l = [b.l for _, b in rows]
        self.c = [b.c for _, b in rows]
        self.idx = {d: i for i, d in enumerate(self.dates)}
        n = len(rows)
        self._pc = [0.0] * (n + 1)
        self._ptr = [0.0] * (n + 1)
        self._py = [0.0] * (n + 1)
        self._pky = [0.0] * (n + 1)
        self._pyy = [0.0] * (n + 1)
        for k in range(n):
            c = self.c[k]
            if k == 0:
                tr = self.h[k] - self.l[k]
            else:
                pc = self.c[k - 1]
                tr = max(self.h[k] - self.l[k], abs(self.h[k] - pc), abs(self.l[k] - pc))
            y = math.log(c) if c > 0 else 0.0
            self._pc[k + 1] = self._pc[k] + c
            self._ptr[k + 1] = self._ptr[k] + tr
            self._py[k + 1] = self._py[k] + y
            self._pky[k + 1] = self._pky[k] + k * y
            self._pyy[k + 1] = self._pyy[k] + y * y

    # كل الدوال تستخدم الشموع قبل end فقط (end نفسها شمعة اليوم ولم تكتمل بعد).
    def sma(self, n: int, end: int) -> float | None:
        if end < n:
            return None
        return (self._pc[end] - self._pc[end - n]) / n

    def atr(self, n: int, end: int) -> float | None:
        if end < n + 1:
            return None
        return (self._ptr[end] - self._ptr[end - n]) / n

    def clenow(self, n: int, end: int) -> float | None:
        """ميل الانحدار الأسي السنوي × R² (طريقة Clenow)."""
        if end < n:
            return None
        a = end - n
        sy = self._py[end] - self._py[a]
        sxy = (self._pky[end] - self._pky[a]) - a * sy      # Σ x·y حيث x = 0..n-1
        syy = self._pyy[end] - self._pyy[a]
        sx = n * (n - 1) / 2
        sxx = (n - 1) * n * (2 * n - 1) / 6
        den_x = n * sxx - sx * sx
        den_y = n * syy - sy * sy
        num = n * sxy - sx * sy
        if den_x <= 0:
            return None
        slope = num / den_x
        r2 = (num * num) / (den_x * den_y) if den_y > 1e-12 else 0.0
        return (math.exp(slope * 252) - 1) * min(r2, 1.0)

    def max_move(self, n: int, end: int) -> float | None:
        if end < n + 1:
            return None
        return max(abs(self.c[k] / self.c[k - 1] - 1) for k in range(end - n, end))


@dataclass
class Trade:
    symbol: str
    setup: str
    entry_date: str
    entry: float
    qty: float
    cost: float = 0.0
    exit_date: str = ""
    exit: float = 0.0
    reason: str = ""

    @property
    def pnl(self) -> float:
        return (self.exit - self.entry) * self.qty - self.cost


@dataclass
class Book:
    """محفظة واحدة: نقد ومراكز وصفقات مغلقة ومنحنى القيمة اليومي."""
    name: str
    cash: float
    cost: float
    pos: dict[str, Trade] = field(default_factory=dict)
    last: dict[str, float] = field(default_factory=dict)
    trades: list[Trade] = field(default_factory=list)
    curve: list[tuple[str, float]] = field(default_factory=list)

    def buy(self, s: str, d: str, px: float, value: float) -> bool:
        value = min(value, self.cash)
        if value < 1 or px <= 0 or s in self.pos:
            return False
        fee = value * self.cost
        self.pos[s] = Trade(s, self.name, d, px, (value - fee) / px, cost=fee)
        self.last[s] = px
        self.cash -= value
        return True

    def sell(self, s: str, d: str, px: float, reason: str) -> None:
        t = self.pos.pop(s)
        gross = t.qty * px
        fee = gross * self.cost
        t.exit, t.exit_date, t.reason = px, d, reason
        t.cost += fee
        self.cash += gross - fee
        self.trades.append(t)
        self.last.pop(s, None)

    def equity(self) -> float:
        """القيمة بأسعار آخر إغلاق معروف (إغلاق الأمس وقت القرار)."""
        return self.cash + sum(t.qty * self.last.get(s, t.entry) for s, t in self.pos.items())

    def mark(self, data: dict[str, Series], d: str) -> None:
        for s in self.pos:
            i = data[s].idx.get(d)
            if i is not None:
                self.last[s] = data[s].c[i]
        self.curve.append((d, self.equity()))

    def close_all(self) -> None:
        if not self.curve:
            return
        d = self.curve[-1][0]
        for s in list(self.pos):
            self.sell(s, d, self.last.get(s, self.pos[s].entry), "نهاية الاختبار")
        self.curve[-1] = (d, self.cash)


class Market:
    def __init__(self, data: dict[str, Series], index: str, stocks: list[str]):
        self.data = data
        self.index = index
        self.stocks = [s for s in stocks if s in data and s != index]
        self.cal = data[index].dates

    def days_from(self, start: str) -> list[str]:
        return [d for d in self.cal if d >= start]

    def bull(self, d: str) -> bool:
        """SPY فوق متوسط 200 يوم (بإغلاق الأمس)."""
        x = self.data[self.index]
        i = x.idx.get(d)
        if i is None or i < 201:
            return False
        return x.c[i - 1] > x.sma(200, i)


def schedule(days: list[str], every: str) -> set[str]:
    """أيام المراجعة: كل يوم، أو أول يوم تداول من الأربعاء فصاعداً كل أسبوع، أو أول يوم في الشهر."""
    if every == "day":
        return set(days)
    out, seen = set(), set()
    for d in days:
        if every == "week":
            y, w, wd = dt.date.fromisoformat(d).isocalendar()
            if wd < 3:
                continue
            k = (y, w)
        else:
            k = d[:7]
        if k not in seen:
            seen.add(k)
            out.add(d)
    return out


# ───────── الطرق المنسوخة: الأسهم ─────────

def run_clenow(m: Market, start: str, budget: float, *, name: str, top_pct: float = 0.2,
               risk: float = 0.001, lookback: int = 90, equal_top: int = 0,
               bear_exit: bool = False) -> Book:
    book = Book(name, budget, STOCK_COST)
    days = m.days_from(start)
    reb = schedule(days, "week")
    for d in days:
        if d in reb:
            bull = m.bull(d)
            ranked: list[tuple[float, str, bool]] = []
            n_univ = 0
            for s in m.stocks:
                x = m.data[s]
                i = x.idx.get(d)
                if i is None or i < max(101, lookback + 1):
                    continue
                n_univ += 1
                sc = x.clenow(lookback, i)
                if sc is None:
                    continue
                ok = x.c[i - 1] > x.sma(100, i) and x.max_move(lookback, i) < 0.15
                ranked.append((sc, s, ok))
            ranked.sort(key=lambda r: r[0], reverse=True)
            zone = equal_top * 2 if equal_top else max(1, int(n_univ * top_pct))
            rank_of = {s: k for k, (_, s, _) in enumerate(ranked)}
            ok_of = {s: ok for _, s, ok in ranked}

            for s in list(book.pos):
                x = m.data[s]
                i = x.idx.get(d)
                if i is None:
                    continue
                why = ""
                if bear_exit and not bull:
                    why = "السوق تحت متوسط 200"
                elif rank_of.get(s, 10 ** 9) >= zone:
                    why = "خرج من قائمة الأقوى"
                elif not ok_of.get(s, False):
                    why = "كسر الاتجاه أو حركة كبيرة"
                if why:
                    book.sell(s, d, x.o[i], why)

            if bull:
                eq = book.equity()
                for k, (_, s, ok) in enumerate(ranked):
                    if k >= zone or (equal_top and len(book.pos) >= equal_top):
                        break
                    if not ok or s in book.pos:
                        continue
                    x = m.data[s]
                    i = x.idx[d]
                    if equal_top:
                        value = eq / equal_top
                    else:
                        a = x.atr(20, i)
                        if not a:
                            continue
                        value = min(eq * risk * x.c[i - 1] / a, eq * MAX_WEIGHT)
                    if book.cash < value * 0.5:
                        break
                    book.buy(s, d, x.o[i], value)
        book.mark(m.data, d)
    book.close_all()
    return book


def run_momentum_12_1(m: Market, start: str, budget: float, *, name: str, top: int = 10) -> Book:
    """الزخم الأكاديمي: عائد 12 شهراً مع تجاهل آخر شهر، أعلى 10، مراجعة شهرية."""
    book = Book(name, budget, STOCK_COST)
    days = m.days_from(start)
    reb = schedule(days, "month")
    for d in days:
        if d in reb:
            ranked = []
            for s in m.stocks:
                x = m.data[s]
                i = x.idx.get(d)
                if i is None or i < 253:
                    continue
                ranked.append((x.c[i - 22] / x.c[i - 253] - 1, s))
            ranked.sort(reverse=True)
            rank_of = {s: k for k, (_, s) in enumerate(ranked)}
            for s in list(book.pos):
                x = m.data[s]
                i = x.idx.get(d)
                if i is not None and rank_of.get(s, 10 ** 9) >= 2 * top:
                    book.sell(s, d, x.o[i], "خرج من قائمة الأقوى")
            eq = book.equity()
            for _, s in ranked:
                if len(book.pos) >= top:
                    break
                if s in book.pos:
                    continue
                value = eq / top
                if book.cash < value * 0.5:
                    break
                book.buy(s, d, m.data[s].o[m.data[s].idx[d]], value)
        book.mark(m.data, d)
    book.close_all()
    return book


def run_ma_cross(m: Market, start: str, budget: float, *, name: str, fast: int = 20,
                 slow: int = 50, weight: float = 0.05, max_pos: int = 20) -> Book:
    """تقاطع المتوسطين: شراء عند صعود المتوسط القصير فوق الطويل، وبيع عند العكس."""
    book = Book(name, budget, STOCK_COST)
    for d in m.days_from(start):
        for s in list(book.pos):
            x = m.data[s]
            i = x.idx.get(d)
            if i is not None and i > slow and x.sma(fast, i) < x.sma(slow, i):
                book.sell(s, d, x.o[i], "تقاطع هابط")
        if len(book.pos) < max_pos:
            sigs = []
            for s in m.stocks:
                if s in book.pos:
                    continue
                x = m.data[s]
                i = x.idx.get(d)
                if i is None or i < slow + 2:
                    continue
                if x.sma(fast, i) > x.sma(slow, i) and x.sma(fast, i - 1) <= x.sma(slow, i - 1):
                    sigs.append((x.c[i - 1] / x.c[i - 21] - 1, s, i))
            sigs.sort(reverse=True)
            eq = book.equity()
            for _, s, i in sigs:
                if len(book.pos) >= max_pos or book.cash < eq * weight * 0.5:
                    break
                book.buy(s, d, m.data[s].o[i], eq * weight)
        book.mark(m.data, d)
    book.close_all()
    return book


def run_hold(data: dict[str, Series], syms: list[str], cal: list[str], start: str,
             budget: float, cost: float, name: str) -> Book:
    """الاحتفاظ: شراء القائمة بأوزان متساوية في أول يوم وعدم البيع."""
    book = Book(name, budget, cost)
    days = [d for d in cal if d >= start]
    if not days:
        return book
    d0 = days[0]
    live = [s for s in syms if s in data and d0 in data[s].idx]
    if not live:
        return book
    for s in live:
        book.buy(s, d0, data[s].o[data[s].idx[d0]], budget / len(live))
    for d in days:
        book.mark(data, d)
    book.close_all()
    return book


# ───────── العملات والصناديق ─────────

def run_crypto_rule(x: Series, sym: str, start: str, budget: float, rule: str, name: str) -> Book:
    """قاعدة اتجاه على عملة واحدة: كل المبلغ داخل أو كله نقد."""
    book = Book(name, budget, CRYPTO_COST)
    data = {sym: x}
    for d in [d for d in x.dates if d >= start]:
        i = x.idx[d]
        if i >= 52:
            held = sym in book.pos
            if rule == "sma50":
                up = x.c[i - 1] > x.sma(50, i)
                if held and not up:
                    book.sell(sym, d, x.o[i], "تحت متوسط 50")
                elif not held and up:
                    book.buy(sym, d, x.o[i], book.cash)
            elif rule == "donchian":
                if held and x.c[i - 1] < min(x.l[i - 11:i - 1]):
                    book.sell(sym, d, x.o[i], "كسر قاع 10 أيام")
                elif not held and x.c[i - 1] > max(x.h[i - 21:i - 1]):
                    book.buy(sym, d, x.o[i], book.cash)
            elif rule == "hold" and not held and not book.trades:
                book.buy(sym, d, x.o[i], book.cash)
        book.mark(data, d)
    book.close_all()
    return book


def merge(books: list[Book], name: str) -> Book:
    """دمج محافظ منفصلة (لكل عملة مبلغها) في نتيجة واحدة."""
    out = Book(name, 0.0, 0.0)
    for b in books:
        out.trades += b.trades
    common = set.intersection(*(set(d for d, _ in b.curve) for b in books)) if books else set()
    vals: dict[str, float] = {}
    for b in books:
        for d, v in b.curve:
            if d in common:
                vals[d] = vals.get(d, 0.0) + v
    out.curve = sorted(vals.items())
    return out


def run_dual_momentum(data: dict[str, Series], risky: list[str], safe: str, budget: float,
                      name: str, lookback: int = 252) -> Book | None:
    """الزخم المزدوج (Antonacci): الأقوى من الأصول الخطرة، إلا إذا كانت الصكوك أقوى منها."""
    syms = risky + [safe]
    if any(s not in data for s in syms):
        return None
    cal = data[risky[0]].dates
    start = next((d for d in cal if all(data[s].idx.get(d, -1) > lookback for s in syms)), None)
    if start is None:
        return None
    book = Book(name, budget, STOCK_COST)
    days = [d for d in cal if d >= start]
    reb = schedule(days, "month") | {days[0]}
    for d in days:
        if d in reb:
            rets = {}
            for s in syms:
                i = data[s].idx.get(d)
                if i is None or i <= lookback:
                    break
                rets[s] = data[s].c[i - 1] / data[s].c[i - 1 - lookback] - 1
            else:
                best = max(risky, key=lambda s: rets[s])
                target = best if rets[best] > rets[safe] else safe
                for s in list(book.pos):
                    if s != target:
                        book.sell(s, d, data[s].o[data[s].idx[d]], "تبديل شهري")
                if target not in book.pos:
                    book.buy(target, d, data[target].o[data[target].idx[d]], book.cash)
        book.mark(data, d)
    book.close_all()
    return book


# ───────── التقرير ─────────

def summary(book: Book, budget: float) -> dict:
    vals = [v for _, v in book.curve]
    if not vals:
        return {"name": book.name, "n": 0}
    d0, d1 = book.curve[0][0], book.curve[-1][0]
    years = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days / 365.25
    final = vals[-1]
    cagr = (final / budget) ** (1 / years) - 1 if years > 0 and final > 0 else 0.0
    st = stats(book.trades)
    closed = sorted(book.trades, key=lambda t: t.entry_date)
    pf1 = pf2 = 0.0
    if closed:
        mid = closed[len(closed) // 2].entry_date
        pf1 = stats([t for t in closed if t.entry_date < mid]).get("profit_factor", 0.0)
        pf2 = stats([t for t in closed if t.entry_date >= mid]).get("profit_factor", 0.0)
    weeks = max(years * 52.18, 1e-9)
    sizes = [t.entry * t.qty + t.cost for t in book.trades]
    return {
        "name": book.name, "d0": d0, "d1": d1, "years": years, "final": final, "cagr": cagr,
        "dd": max_drawdown(vals), "n": st.get("n", 0), "win": st.get("win_rate", 0.0),
        "pf": st.get("profit_factor", 0.0), "pf1": pf1, "pf2": pf2,
        "per_week": st.get("n", 0) / weeks,
        "avg_size": sum(sizes) / len(sizes) if sizes else 0.0,
        "ok": st.get("n", 0) >= PASS_TRADES and pf1 > PASS_PF and pf2 > PASS_PF,
    }


def _pf(x: float) -> str:
    return "∞" if x == float("inf") else f"{x:.2f}"


def table(rows: list[dict], budget: float, judge: bool = True) -> list[str]:
    head = ("| الطريقة | العائد السنوي | 1,000$ صارت | أسوأ هبوط | الصفقات | بالأسبوع | متوسط الصفقة "
            "| نسبة الربح | معامل الربح | النصف 1 / 2 | الحكم |")
    out = [head, "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in rows:
        if not r.get("n") and not r.get("final"):
            out.append(f"| {r['name']} | — | — | — | 0 | — | — | — | — | — | لا بيانات |")
            continue
        verdict = ("تنجح ✅" if r["ok"] else
                   ("صفقات قليلة للحكم" if r["n"] < PASS_TRADES else "لا تنجح ❌")
                   ) if judge and not r.get("ref") else "مرجع"
        scale = 1000 / budget
        out.append(
            f"| {r['name']} | {r['cagr']:+.1%} | ${r['final'] * scale:,.0f} | {r['dd']:.1%} | {r['n']} | "
            f"{r['per_week']:.1f} | ${r['avg_size'] * scale:,.0f} | {r['win']:.0%} | {_pf(r['pf'])} | "
            f"{'—' if verdict == 'مرجع' else _pf(r['pf1']) + ' / ' + _pf(r['pf2'])} | {verdict} |")
    return out


def yearly(books: list[Book]) -> list[str]:
    """عائد كل سنة ميلادية لكل طريقة."""
    years = sorted({d[:4] for b in books for d, _ in b.curve})
    out = ["| الطريقة | " + " | ".join(years) + " |", "|---|" + "---:|" * len(years)]
    for b in books:
        if not b.curve:
            continue
        ends: dict[str, float] = {}
        for d, v in b.curve:
            ends[d[:4]] = v
        prev = b.curve[0][1]
        cells = []
        for y in years:
            if y not in ends:
                cells.append("—")
                continue
            cells.append(f"{ends[y] / prev - 1:+.0%}")
            prev = ends[y]
        out.append(f"| {b.name} | " + " | ".join(cells) + " |")
    return out


def top_trades(books: list[Book], k: int = 5) -> list[str]:
    """أكبر الصفقات ربحاً لكل طريقة — للتأكد أن الأرقام حقيقية وليست خطأ بيانات."""
    out = []
    for b in books:
        best = sorted(b.trades, key=lambda t: t.pnl, reverse=True)[:k]
        total = sum(t.pnl for t in b.trades) or 1.0
        share = sum(t.pnl for t in best) / total
        cells = ", ".join(f"{t.symbol} {t.entry_date}→{t.exit_date} {t.exit / t.entry - 1:+.0%}" for t in best)
        out.append(f"- **{b.name}** (أكبر {k} صفقات = {share:.0%} من صافي الربح): {cells}")
    return out


SOURCES = [
    "- Clenow، كتاب *Stocks on the Move* ونسخه في منتديات QuantConnect وTradingView: "
    "https://www.quantconnect.com/forum/discussion/3136/andreas-f-clenow-momentum/",
    "- مراجعة 30 سنة من بيانات الزخم بعد نشره (Alpha Architect): "
    "https://alphaarchitect.com/2022/10/momentum-factor-investing-30-years-of-out-of-sample-data/",
    "- دروس X لبناء وكيل Claude مع Alpaca بتقاطع المتوسطين 20/50.",
    "- الزخم المزدوج (Gary Antonacci) بصناديق حلال بدل الصناديق العادية.",
]


SECTORS = ["XLK", "XLV", "XLE", "XLI", "XLB", "XLY", "XLP", "XLU", "XLC", "XLRE"]   # بدون XLF (البنوك)


def build_report(stock_rows, stock_books, bench_rows, crypto_rows, etf_rows, meta,
                 sector_rows=None, sector_books=None) -> list[str]:
    lines = [
        "# اختبار الطرق المنسوخة من الناس",
        "",
        f"الأسهم: {meta['stock_period']} (~{meta['stock_years']:.1f} سنة) · {meta['n_stocks']} سهماً "
        f"من قائمة SPUS · بيانات {meta['feed']} · رأس المال $1,000 · "
        "تكلفة 0.05% لكل جهة في الأسهم و0.25% في العملات.",
        "",
        f"**المعيار (محدد قبل التشغيل):** معامل الربح أعلى من {PASS_PF} في النصف الأول والثاني من الفترة، "
        f"و{PASS_TRADES} صفقة على الأقل. نفس المعيار اللي سقط فيه التداول السريع.",
        "",
        "## الأسهم",
        "",
    ] + table(stock_rows, 1000) + [
        "",
        "**للمرجع، بدون تداول:**",
        "",
    ] + table(bench_rows, 1000, judge=False) + [
        "",
        "## كل سنة لحالها",
        "",
    ] + yearly(stock_books) + [
        "",
        "## من وين جا الربح (أكبر الصفقات)",
        "",
    ] + top_trades(stock_books[:-len(bench_rows)] if bench_rows else stock_books) + [
        "",
        "## اختبار بلا انحياز: نفس قواعد Clenow على صناديق القطاعات",
        "",
        "صناديق القطاعات موجودة طول الفترة، فما فيها انحياز «أسهم اليوم الناجحة». "
        "ليست مفلترة شرعياً (استبعدنا البنوك XLF)، واستخدمناها للحكم على القاعدة فقط، لا للتداول.",
        "",
    ] + (table(sector_rows, 1000) if sector_rows else ["- لا بيانات."]) + [
        "",
    ] + (yearly(sector_books) if sector_books else []) + [
        "",
        f"## العملات الرقمية (BTC وETH، $100 لكل عملة، {meta['crypto_period']})",
        "",
    ] + table(crypto_rows, 200) + [
        "",
        f"## الصناديق الحلال ({meta['etf_period']})",
        "",
    ] + table(etf_rows, 1000) + [
        "",
        "## المصادر",
        "",
    ] + SOURCES + [
        "",
        "## حدود هذا الاختبار",
        "",
        "- قائمة الأسهم هي مكوّنات SPUS الحالية: أسهم نجحت حتى اليوم، فالأرقام متفائلة. "
        "لذلك المقارنة العادلة مع «الاحتفاظ بنفس القائمة».",
        "- Clenow الأصلي يعيد ضبط أحجام المراكز كل أسبوعين، وهذا غير مطبّق هنا للتبسيط.",
        "- لا يشمل الأخبار ولا الأرباح الفصلية ولا التطهير الشرعي.",
        "- الأداء الماضي لا يضمن المستقبل.",
    ]
    return lines


def main() -> None:
    from .broker import Broker
    from .universe import load_stocks

    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=10)
    args = ap.parse_args()
    t0 = time.time()

    b = Broker()
    stocks, src = load_stocks()
    ok = b.tradable(stocks)
    stocks = [s for s in stocks if ok.get(s)]
    days = int(args.years * 365) + 420
    end = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    feed = "sip" if b.sip_history_ok() else "iex"
    print(f"data feed: {feed} · {len(stocks)} stocks ({src})", flush=True)
    raw = b.daily_bars(stocks + [config.MARKET_INDEX, "SPUS", "GLD", "SPSK", "RSP"] + SECTORS, days=days,
                       feed=feed, end=end)
    raw_c = b.daily_bars(config.CRYPTO, days=days, end=end)
    print(f"fetched in {time.time() - t0:.0f}s", flush=True)

    data = {s: Series(v) for s, v in raw.items() if v}
    m = Market(data, config.MARKET_INDEX, stocks)
    cal = m.cal
    start = cal[min(len(cal) - 1, 260)]       # فترة تسخين للمؤشرات (سنة)
    budget = 1000.0

    runs = [
        ("Clenow الأصلي", lambda: run_clenow(m, start, budget, name="Clenow الأصلي")),
        ("Clenow أعلى 10", lambda: run_clenow(m, start, budget, name="Clenow أعلى 10", equal_top=10)),
        ("Clenow + خروج وقت الهبوط", lambda: run_clenow(m, start, budget, name="Clenow + خروج وقت الهبوط",
                                                         bear_exit=True)),
        ("زخم 12-1 الأكاديمي", lambda: run_momentum_12_1(m, start, budget, name="زخم 12-1 الأكاديمي")),
        ("تقاطع 20/50 (دروس X)", lambda: run_ma_cross(m, start, budget, name="تقاطع 20/50 (دروس X)")),
    ]
    stock_books = []
    for label, fn in runs:
        t1 = time.time()
        stock_books.append(fn())
        print(f"done: {label} in {time.time() - t1:.0f}s", flush=True)

    bench_books = [
        run_hold(data, m.stocks, cal, start, budget, STOCK_COST, "الاحتفاظ بنفس القائمة (أوزان متساوية)"),
        run_hold(data, [config.MARKET_INDEX], cal, start, budget, STOCK_COST, "الاحتفاظ بـ SPY"),
        run_hold(data, ["RSP"], cal, start, budget, STOCK_COST,
                 "صندوق الأوزان المتساوية الحقيقي RSP (بلا انحياز بقاء)"),
    ]

    crypto_rows = []
    cdata = {s: Series(v) for s, v in raw_c.items() if v}
    crypto_period = "—"
    crypto_budget = 200.0                      # $100 لكل عملة
    if len(cdata) == len(config.CRYPTO):
        c0 = max(cdata[s].dates[min(len(cdata[s].dates) - 1, 60)] for s in cdata)
        for rule, label in (("sma50", "فوق متوسط 50 يوماً"), ("donchian", "اختراق 20/10 (Donchian)"),
                            ("hold", "الاحتفاظ (مرجع)")):
            merged = merge([run_crypto_rule(cdata[s], s, c0, crypto_budget / len(cdata), rule, label)
                            for s in cdata], label)
            crypto_rows.append(summary(merged, crypto_budget))
        crypto_rows[-1]["ref"] = True
        crypto_period = f"{c0} → {crypto_rows[0].get('d1', '—')}"

    etf_rows = []
    etf_period = "—"
    dm = run_dual_momentum(data, ["SPUS", "GLD"], "SPSK", budget, "الزخم المزدوج (SPUS/ذهب/صكوك)")
    if dm and dm.curve:
        etf_rows.append(summary(dm, budget))
        hold = run_hold(data, ["SPUS"], data["SPUS"].dates, dm.curve[0][0], budget, STOCK_COST,
                        "الاحتفاظ بـ SPUS (مرجع)")
        etf_rows.append(summary(hold, budget) | {"ref": True})
        etf_period = f"{dm.curve[0][0]} → {dm.curve[-1][0]}"

    ms = Market(data, config.MARKET_INDEX, [x for x in SECTORS if x in data])
    sector_books = [
        run_clenow(ms, start, budget, name="Clenow على القطاعات (أعلى 3 + خروج وقت الهبوط)",
                   equal_top=3, bear_exit=True),
        run_clenow(ms, start, budget, name="Clenow على القطاعات (أعلى 3)", equal_top=3),
        run_hold(data, ms.stocks, cal, start, budget, STOCK_COST, "الاحتفاظ بنفس الصناديق"),
    ]
    sector_rows = [summary(x, budget) for x in sector_books]
    sector_rows[-1]["ref"] = True

    stock_rows = [summary(x, budget) for x in stock_books]
    bench_rows = [summary(x, budget) for x in bench_books]
    meta = {
        "stock_period": f"{stock_rows[0]['d0']} → {stock_rows[0]['d1']}",
        "stock_years": stock_rows[0]["years"], "n_stocks": len(m.stocks),
        "feed": "السوق المجمّع SIP" if feed == "sip" else "IEX",
        "crypto_period": crypto_period, "etf_period": etf_period,
    }
    lines = build_report(stock_rows, stock_books + bench_books, bench_rows, crypto_rows, etf_rows, meta,
                         sector_rows, sector_books)
    Path(__file__).resolve().parent.parent.joinpath("copy_strategies_report.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"total {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
