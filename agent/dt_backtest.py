"""اختبار التداول السريع على التاريخ — شموع 5 دقائق، بنفس قواعد المتداول الحي.

التشغيل (على GitHub، لأن بيانات Alpaca لا تصل من مكان آخر):
  python -m agent.dt_backtest --months 12

النتيجة: daytrade_backtest_report.md — مقارنة نسخ القواعد، مع تقسيم الفترة لنصفين.

معيار النجاح (محدد مسبقاً قبل رؤية النتائج، حتى لا نختار نسخة بالصدفة):
  معامل الربح > 1.1 في النصف الأول وفي النصف الثاني، و200 صفقة على الأقل.

الافتراضات (متحفظة):
- الإشارة على الشموع المكتملة؛ الدخول بسعر افتتاح الشمعة التالية.
- لمس الوقف والهدف في نفس الشمعة → نفترض الوقف أولاً.
- فجوة تحت الوقف → الخروج بسعر الافتتاح (خسارة أكبر من المخطط).
- رفع الوقف (حماية الربح) يعتمد على سعر إغلاق الشمعة، لا أعلى سعر فيها.
- انزلاق سعري 0.02% في كل عملية شراء وبيع. لا عمولات (Alpaca بلا عمولة على الأسهم).
- لا يشمل فلتر الأخبار ولا فلتر الأرباح (لا بيانات تاريخية لهما): الاختبار يتضمن فجوات الأرباح،
  فهو أسوأ قليلاً من الحي في هذه النقطة.
- قائمة الأسهم هي مكوّنات SPUS الحالية (انحياز بقاء بسيط).
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import time
from array import array
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config
from .daystrategy import daily_context, evaluate_intraday, market_ok
from .indicators import Bar
from .state import trading_days_between

NY = ZoneInfo("America/New_York")
OPEN_MIN, CLOSE_MIN = 9 * 60 + 30, 16 * 60
SLIPPAGE = 0.0002
CAPITAL = config.BUDGET_USD
RESERVE = config.CRYPTO_BUDGET_USD          # نقد محجوز للعملات كما في الحي


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


@dataclass
class DTrade:
    symbol: str
    setup: str
    entry_date: str
    entry_min: int
    entry: float
    qty: float
    atr: float
    exit_date: str = ""
    exit: float = 0.0
    reason: str = ""

    @property
    def pnl(self) -> float:
        return (self.exit - self.entry) * self.qty


@dataclass
class DResult:
    trades: list[DTrade] = field(default_factory=list)
    curve: list[tuple[str, float]] = field(default_factory=list)


# ───────── المحرك (بلا إنترنت) ─────────

def simulate(intraday: dict[str, dict[str, array]], ctx_by_day: dict[str, dict[str, dict]],
             days: list[str], stocks: set[str], index_sym: str = "SPY") -> DResult:
    """intraday[sym][date] = array('f') من [دقيقة, o, h, l, c, v] × عدد الشموع (جلسة نظامية فقط)."""
    res = DResult()
    cash = CAPITAL - RESERVE
    open_pos: dict[str, dict] = {}
    last_close: dict[str, float] = {}

    for d in days:
        ctx = ctx_by_day.get(d, {})
        # شموع اليوم: لكل رمز قائمة (دقيقة البداية، Bar)
        today: dict[str, tuple[list[int], list[Bar]]] = {}
        for s, per_day in intraday.items():
            arr = per_day.get(d)
            if not arr:
                continue
            mins = [int(arr[k]) for k in range(0, len(arr), 6)]
            bars = [Bar(arr[k + 1], arr[k + 2], arr[k + 3], arr[k + 4], arr[k + 5]) for k in range(0, len(arr), 6)]
            today[s] = (mins, bars)
        if index_sym not in today:
            continue
        spy_ctx = ctx.get(index_sym)
        eligible = [s for s in today if s != index_sym and s in ctx
                    and ctx[s]["prev_close"] > ctx[s]["sma20"]
                    and config.DT_MIN_ATR_PCT <= ctx[s]["atr"] / max(ctx[s]["prev_close"], 1e-9) <= config.DT_MAX_ATR_PCT * 1.5]
        new_today, stopped, recent = 0, set(), []
        pending: list[tuple] = []          # (sig) تُنفّذ بافتتاح الشمعة التالية
        ptr = {s: 0 for s in today}        # عدد الشموع المكتملة لكل رمز

        def close_pos(s: str, px: float, why: str):
            nonlocal cash
            p = open_pos.pop(s)
            t = p["trade"]
            t.exit, t.exit_date, t.reason = px * (1 - SLIPPAGE), d, why
            cash += t.exit * t.qty
            res.trades.append(t)
            if why.startswith("وقف خسارة") or why == "فجوة تحت الوقف":
                stopped.add(s)

        first_bar_seen: set[str] = set()
        for slot in range(OPEN_MIN, CLOSE_MIN, 5):
            # (أ) تنفيذ الدخول المعلّق بافتتاح هذه الشمعة
            still = []
            for sig in pending:
                mins, bars = today.get(sig.symbol, ([], []))
                k = ptr.get(sig.symbol, 0)
                if k < len(mins) and mins[k] == slot:
                    px = bars[k].o * (1 + SLIPPAGE)
                    size = min(config.DT_POSITION_USD, cash - CAPITAL * config.CASH_BUFFER)
                    if size >= 10 and sig.symbol not in open_pos:
                        cash -= size
                        a = sig.atr_d
                        open_pos[sig.symbol] = {
                            "trade": DTrade(sig.symbol, sig.setup, d, slot, px, size / px, a),
                            "entry": px, "atr": a,
                            "stop": px - config.DT_STOP_ATR * a, "target": px + config.DT_TARGET_ATR * a,
                            "entered_bar": True,
                        }
                        new_today += 1
                        recent.append(slot)
                elif k < len(mins):
                    still.append(sig)          # لا شمعة في هذه الخمس دقائق — ننتظر التالية
            pending = still

            # (ب) الخروج على الشمعة التي تبدأ الآن
            for s in list(open_pos):
                mins, bars = today.get(s, ([], []))
                k = ptr.get(s, 0)
                if not (k < len(mins) and mins[k] == slot):
                    continue
                p, b = open_pos[s], bars[k]
                if s not in first_bar_seen:
                    first_bar_seen.add(s)
                    if (p["trade"].entry_date != d
                            and trading_days_between(p["trade"].entry_date, d) >= config.DT_MAX_HOLD_DAYS):
                        close_pos(s, b.o, "انتهت المدة")
                        continue
                if b.o <= p["stop"] and not p.get("entered_bar"):
                    close_pos(s, b.o, "فجوة تحت الوقف" if b.o < p["stop"] else "وقف خسارة")
                elif b.l <= p["stop"]:
                    close_pos(s, p["stop"], "وقف خسارة" if p["stop"] < p["entry"] else
                              ("وقف عند سعر الدخول" if p["stop"] == p["entry"] else "وقف متحرك"))
                elif b.o >= p["target"] and not p.get("entered_bar"):
                    close_pos(s, b.o, "الهدف")
                elif b.h >= p["target"]:
                    close_pos(s, p["target"], "الهدف")
                elif config.DT_EOD_EXIT and hhmm(slot) >= config.DT_EOD_EXIT_TIME:
                    close_pos(s, b.c, "إغلاق آخر الجلسة")
                else:
                    p["entered_bar"] = False
                    if b.c >= p["entry"] + config.DT_BREAKEVEN_ATR * p["atr"]:
                        p["stop"] = max(p["stop"], p["entry"])
                    if b.c >= p["entry"] + config.DT_TRAIL_START_ATR * p["atr"]:
                        p["stop"] = max(p["stop"], b.c - config.DT_TRAIL_ATR * p["atr"])

            # الشمعة اكتملت: تقدّم المؤشرات
            for s, (mins, bars) in today.items():
                k = ptr[s]
                if k < len(mins) and mins[k] == slot:
                    ptr[s] = k + 1
                    last_close[s] = bars[k].c

            # (ج) البحث عن دخول بعد اكتمال الشمعة (وقت القرار = نهاية الشمعة)
            decide = slot + 5
            t = hhmm(decide)
            if not (config.DT_ENTRY_START <= t <= config.DT_ENTRY_END) or d in config.FOMC_DECISION_DATES:
                continue
            recent = [m for m in recent if decide - m < 30]
            slots = min(config.DT_MAX_OPEN - len(open_pos) - len(pending),
                        config.DT_MAX_NEW_PER_DAY - new_today - len(pending),
                        config.DT_MAX_NEW_PER_30MIN - len(recent) - len(pending))
            if slots <= 0:
                continue
            spy_mins, spy_bars = today[index_sym]
            spy_done = spy_bars[:ptr[index_sym]]
            healthy, _ = market_ok(spy_done)
            spy_chg = (spy_done[-1].c / spy_ctx["prev_close"] - 1) if spy_done and spy_ctx else 0.0
            sigs = []
            for s in eligible:
                if s in open_pos or s in stopped or any(p.symbol == s for p in pending):
                    continue
                if not healthy and s in stocks:
                    continue
                k = ptr[s]
                if k < config.DT_ORB_BARS + 1:
                    continue
                sig = evaluate_intraday(s, today[s][1][:k], ctx[s], t, spy_chg)
                if sig:
                    sigs.append(sig)
            sigs.sort(key=lambda x: x.score, reverse=True)
            pending.extend(sigs[:slots])

        mtm = cash + RESERVE + sum(p["trade"].qty * last_close.get(s, p["entry"]) for s, p in open_pos.items())
        res.curve.append((d, mtm))
    # ما بقي مفتوحاً في النهاية يُحسب بآخر سعر
    for s in list(open_pos):
        p = open_pos.pop(s)
        t = p["trade"]
        t.exit, t.exit_date, t.reason = last_close.get(s, p["entry"]), days[-1] if days else "", "نهاية الاختبار"
        res.trades.append(t)
    return res


# ───────── المقاييس ─────────

def stats(trades: list[DTrade]) -> dict:
    if not trades:
        return {"n": 0, "win": 0.0, "pf": 0.0, "net": 0.0, "avg_w": 0.0, "avg_l": 0.0}
    w = [t.pnl for t in trades if t.pnl > 0]
    l = [t.pnl for t in trades if t.pnl <= 0]
    return {
        "n": len(trades), "win": len(w) / len(trades),
        "pf": sum(w) / abs(sum(l)) if l and sum(l) else float("inf"),
        "net": sum(w) + sum(l),
        "avg_w": sum(w) / len(w) if w else 0.0, "avg_l": sum(l) / len(l) if l else 0.0,
    }


def max_dd(curve: list[tuple[str, float]]) -> float:
    peak, worst = 0.0, 0.0
    for _, v in curve:
        peak = max(peak, v)
        if peak:
            worst = min(worst, v / peak - 1)
    return worst


def passes(h1: dict, h2: dict, total: dict) -> bool:
    return total["n"] >= 200 and h1["pf"] > 1.1 and h2["pf"] > 1.1


VARIANTS: list[tuple[str, dict]] = [
    ("القواعد الحالية", {}),
    ("ارتداد VWAP فقط", {"DT_ENABLE_ORB": False}),
    ("اختراق الافتتاح فقط", {"DT_ENABLE_VWAP": False}),
    ("هدف 0.75 ووقف 0.5 × ATR", {"DT_TARGET_ATR": 0.75, "DT_STOP_ATR": 0.5, "DT_BREAKEVEN_ATR": 0.4,
                                  "DT_TRAIL_START_ATR": 0.6, "DT_TRAIL_ATR": 0.35}),
    ("هدف 1.0 ووقف 0.5 × ATR", {"DT_TARGET_ATR": 1.0, "DT_STOP_ATR": 0.5, "DT_BREAKEVEN_ATR": 0.5,
                                 "DT_TRAIL_START_ATR": 0.7, "DT_TRAIL_ATR": 0.35}),
    ("بلا مبيت (إغلاق آخر اليوم)", {"DT_EOD_EXIT": True}),
    ("فقط إذا SPY صاعد في يومه", {"DT_REQUIRE_SPY_UP": True}),
]


def run_variants(intraday, ctx_by_day, days, stocks, log=print) -> list[dict]:
    mid = days[len(days) // 2] if days else ""
    out = []
    for name, overrides in VARIANTS:
        saved = {k: getattr(config, k) for k in overrides}
        try:
            for k, v in overrides.items():
                setattr(config, k, v)
            t0 = time.time()
            res = simulate(intraday, ctx_by_day, days, stocks)
        finally:
            for k, v in saved.items():
                setattr(config, k, v)
        closed = [t for t in res.trades if t.reason != "نهاية الاختبار"]
        total = stats(closed)
        h1 = stats([t for t in closed if t.entry_date < mid])
        h2 = stats([t for t in closed if t.entry_date >= mid])
        final = res.curve[-1][1] if res.curve else CAPITAL
        by_setup = {k: stats([t for t in closed if t.setup == k]) for k in ("اختراق الافتتاح", "ارتداد VWAP")}
        reasons: dict[str, int] = defaultdict(int)
        for t in closed:
            reasons[t.reason] += 1
        out.append({"name": name, "total": total, "h1": h1, "h2": h2, "final": final,
                    "dd": max_dd(res.curve), "pass": passes(h1, h2, total),
                    "by_setup": by_setup, "reasons": dict(reasons), "mid": mid})
        log(f"done {name}: {total['n']} trades, PF {total['pf']:.2f}, net {total['net']:+.2f} ({time.time() - t0:.0f}s)")
    return out


def report(rows: list[dict], days: list[str], n_symbols: int) -> list[str]:
    def pf(x):
        return "∞" if x == float("inf") else f"{x:.2f}"
    first, last = (days[0], days[-1]) if days else ("—", "—")
    lines = [
        "# اختبار التداول السريع على التاريخ (شموع 5 دقائق)",
        "",
        f"الفترة: {first} → {last} ({len(days)} يوم تداول) · {n_symbols} رمزاً · رأس المال 1,000$ (800$ للأسهم)",
        "",
        "**معيار النجاح (محدد قبل التشغيل):** معامل الربح > 1.1 في النصف الأول **و** في النصف الثاني، و200 صفقة على الأقل.",
        "",
        "| النسخة | الصفقات | نسبة الربح | معامل الربح | الصافي $ | 1,000$ صارت | أسوأ هبوط | النصف الأول | النصف الثاني | تنجح؟ |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for r in rows:
        t = r["total"]
        lines.append(f"| {r['name']} | {t['n']} | {t['win']:.0%} | {pf(t['pf'])} | {t['net']:+,.2f} | "
                     f"{r['final']:,.0f} | {r['dd']:.1%} | {pf(r['h1']['pf'])} | {pf(r['h2']['pf'])} | "
                     f"{'✅' if r['pass'] else '❌'} |")
    base = rows[0] if rows else None
    if base:
        lines += ["", "## تفاصيل القواعد الحالية", "",
                  "| النوع | الصفقات | نسبة الربح | متوسط الربح | متوسط الخسارة | معامل الربح | الصافي |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for k, s in base["by_setup"].items():
            if s["n"]:
                lines.append(f"| {k} | {s['n']} | {s['win']:.0%} | ${s['avg_w']:.2f} | ${s['avg_l']:.2f} | "
                             f"{pf(s['pf'])} | {s['net']:+,.2f} |")
        lines += ["", "أسباب الخروج: " + "، ".join(f"{k} {v}" for k, v in
                                                  sorted(base["reasons"].items(), key=lambda x: -x[1]))]
    winners = [r for r in rows if r["pass"]]
    lines += ["", "## الخلاصة", ""]
    if winners:
        best = max(winners, key=lambda r: r["total"]["net"])
        lines.append(f"- **نجحت {len(winners)} نسخة.** الأفضل: **{best['name']}** "
                     f"(معامل ربح {pf(best['total']['pf'])}، صافي {best['total']['net']:+,.2f}$).")
    else:
        lines.append("- **لم تنجح أي نسخة** بالمعيار المحدد مسبقاً.")
    lines += ["", "_حدود الاختبار: بلا فلتر أخبار أو أرباح، بيانات IEX، قائمة SPUS الحالية، انزلاق 0.02%. "
                  "الأداء الماضي لا يضمن المستقبل._"]
    return lines


# ───────── جلب البيانات (على GitHub) ─────────

def fetch_intraday(b, symbols: list[str], start: str, end: str, log=print) -> dict[str, dict[str, array]]:
    data: dict[str, dict[str, array]] = defaultdict(dict)
    for i in range(0, len(symbols), 40):
        batch = symbols[i:i + 40]
        token, pages = None, 0
        while True:
            params = {"symbols": ",".join(batch), "timeframe": "5Min", "start": start, "end": end,
                      "limit": 10000, "feed": "iex", "adjustment": "all"}
            if token:
                params["page_token"] = token
            for attempt in range(5):
                r = b.s.get(f"{config.DATA_BASE_URL}/v2/stocks/bars", params=params, timeout=60)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(3 * (attempt + 1))
                    continue
                r.raise_for_status()
                break
            resp = r.json()
            for sym, bars in (resp.get("bars") or {}).items():
                per = data[sym]
                for x in bars:
                    t = dt.datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(NY)
                    m = t.hour * 60 + t.minute
                    if not (OPEN_MIN <= m < CLOSE_MIN):
                        continue
                    day = t.strftime("%Y-%m-%d")
                    arr = per.get(day)
                    if arr is None:
                        arr = per[day] = array("f")
                    arr.extend((m, x["o"], x["h"], x["l"], x["c"], x.get("v", 0)))
            pages += 1
            token = resp.get("next_page_token")
            if not token:
                break
        log(f"fetched {min(i + 40, len(symbols))}/{len(symbols)} symbols ({pages} pages)")
    return data


def main() -> None:
    from .broker import Broker
    from .universe import load_stocks

    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=12)
    args = ap.parse_args()

    b = Broker()
    stocks, _ = load_stocks()
    ok = b.tradable(stocks + config.METALS)
    stocks = [s for s in stocks if ok.get(s)]
    symbols = stocks + [m for m in config.METALS if ok.get(m)]
    end = dt.datetime.now(dt.timezone.utc).date()
    start = end - dt.timedelta(days=int(args.months * 30.5))

    daily = b.daily_bars(symbols + ["SPY"], days=int(args.months * 30.5) + 90)
    t0 = time.time()
    intraday = fetch_intraday(b, symbols + ["SPY"], f"{start}T00:00:00Z", f"{end}T00:00:00Z")
    print(f"data fetched in {time.time() - t0:.0f}s", flush=True)

    days = sorted(intraday["SPY"].keys())
    ctx_by_day: dict[str, dict[str, dict]] = defaultdict(dict)
    for s, series in daily.items():
        dates = [d for d, _ in series]
        bars = [x for _, x in series]
        for d in days:
            k = bisect.bisect_left(dates, d)   # عدد الشموع اليومية قبل يوم d
            if k >= 21:
                c = daily_context(bars[max(0, k - 60):k])
                if c:
                    ctx_by_day[d][s] = c
    rows = run_variants(intraday, ctx_by_day, days, set(stocks))
    lines = report(rows, days, len(symbols))
    Path(__file__).resolve().parent.parent.joinpath("daytrade_backtest_report.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
