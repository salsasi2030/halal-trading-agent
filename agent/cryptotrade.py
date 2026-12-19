"""متداول العملات الرقمية — BTC و ETH، صفقات صغيرة كثيرة، على مدار الساعة.

كل دقيقة:   يفحص الصفقات المفتوحة (هدف +1.5%، وقف −1%، حماية الربح، 24 ساعة كحد أعلى).
كل 5 دقائق: يبحث عن دخول على شموع 5 دقائق (ارتداد إلى المتوسط في اتجاه صاعد، أو اختراق بحجم).

ملفاته مستقلة عن متداول الأسهم: crypto_state.json و crypto_trades.csv و crypto_report.md.

التشغيل:
  python -m agent.cryptotrade --loop     حلقة متواصلة (GitHub Actions)
  python -m agent.cryptotrade            تمريرة واحدة
  python -m agent.cryptotrade --dry-run  حساب فقط، بلا أوامر
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from . import config
from .broker import Broker
from .indicators import Bar, closes_strong, is_bullish, is_bullish_engulfing, is_hammer, sma
from .universe import key

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "crypto_state.json"
TRADES_CSV = ROOT / "crypto_trades.csv"
REPORT_MD = ROOT / "crypto_report.md"
FIELDS = ["date_utc", "symbol", "side", "notional_usd", "qty", "reason", "order_id", "status"]


# ───────── المنطق (دوال صافية) ─────────

@dataclass
class CryptoSignal:
    symbol: str
    setup: str
    score: float
    price: float
    reason: str


def evaluate_crypto(symbol: str, bars: list[Bar]) -> CryptoSignal | None:
    """bars = شموع 5 دقائق المكتملة لآخر ~24 ساعة."""
    if len(bars) < 100:
        return None
    closes = [b.c for b in bars]
    last, prev = bars[-1], bars[-2]
    s24, s96 = sma(closes, 24), sma(closes, 96)       # ساعتان و8 ساعات
    if not s24 or not s96:
        return None
    if not (last.c > s96 and s24 > s96):             # اتجاه صاعد فقط
        return None
    avg_vol = sum(b.v for b in bars[-25:-1]) / 24
    vol_ratio = last.v / avg_vol if avg_vol else 0

    # 1) اختراق قمة الساعتين بحجم وإغلاق قوي (الأقوى، يُفحص أولاً)
    hi = max(x.h for x in bars[-25:-1])
    if last.c > hi and prev.c <= hi and vol_ratio >= 1.5 and closes_strong(last, 0.7):
        return CryptoSignal(symbol, "اختراق", 8 + vol_ratio, last.c,
                            f"اخترق قمة الساعتين ({hi:,.2f}) بحجم {vol_ratio:.1f}× وإغلاق قوي")
    # 2) ارتداد إلى متوسط الساعتين بشمعة انعكاس
    if last.l <= s24 * 1.002 and last.c > s24 and (is_hammer(last) or is_bullish_engulfing(prev, last)
                                                    or is_bullish(last)):
        return CryptoSignal(symbol, "ارتداد للمتوسط", 5 + vol_ratio, last.c,
                            f"اتجاه صاعد، لمس متوسط الساعتين ({s24:,.2f}) وارتد بشمعة خضراء")
    return None


def cr_meta(entry: float, setup: str, now: dt.datetime) -> dict:
    return {
        "entry": round(entry, 6),
        "stop": round(entry * (1 - config.CR_STOP_PCT), 6),
        "target": round(entry * (1 + config.CR_TARGET_PCT), 6),
        "setup": setup,
        "opened": now.isoformat(timespec="seconds"),
    }


def cr_check_exit(meta: dict, price: float, now: dt.datetime) -> tuple[str | None, dict]:
    meta = dict(meta)
    entry = meta["entry"]
    if price <= meta["stop"]:
        if meta["stop"] > entry:
            label = "وقف متحرك (ربح محمي)"
        elif meta["stop"] == entry:
            label = "وقف عند سعر الدخول"
        else:
            label = "وقف خسارة"
        return f"{label}: {price:,.2f} ≤ {meta['stop']:,.2f}", meta
    if price >= meta["target"]:
        return f"الهدف تحقق: {price:,.2f} ≥ {meta['target']:,.2f}", meta
    hours = (now - dt.datetime.fromisoformat(meta["opened"])).total_seconds() / 3600
    if hours >= config.CR_MAX_HOLD_HOURS:
        return f"انتهت المدة ({hours:.0f} ساعة)", meta
    if price >= entry * (1 + config.CR_BREAKEVEN_PCT):
        meta["stop"] = max(meta["stop"], round(entry, 6))
    if price >= entry * (1 + config.CR_TRAIL_START_PCT):
        meta["stop"] = max(meta["stop"], round(price * (1 - config.CR_TRAIL_PCT), 6))
    return None, meta


# ───────── التشغيل ─────────

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")


def log_trades(rows: list[dict]) -> None:
    new = not TRADES_CSV.exists()
    with TRADES_CSV.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


class CryptoTrader:
    def __init__(self, broker: Broker, dry: bool = False):
        self.b = broker
        self.dry = dry
        self.last_scan = ""
        self.lines: list[str] = []

    def run_once(self, now: dt.datetime | None = None) -> list[str]:
        now = now or dt.datetime.now(dt.timezone.utc)
        today = now.strftime("%Y-%m-%d")
        state = load_state()
        before = json.dumps(state, sort_keys=True)
        state.setdefault("positions", {})
        state.setdefault("last_stop", {})
        if state.get("day") != today:
            state["day"], state["new_today"] = today, 0

        acct = self.b.account()
        if acct.get("trading_blocked") or acct.get("account_blocked"):
            return ["⛔ الحساب موقوف من الوسيط."]
        names = {key(c): c for c in config.CRYPTO_TRADE}
        positions = {k: p for k, p in self.b.positions().items() if k in names}
        actions, rows = [], []

        def record(symbol, side, reason, res, notional=None, qty=None):
            status, oid = ("dry-run", "") if self.dry else (res.get("status", ""), res.get("id", ""))
            rows.append({"date_utc": now.isoformat(timespec="seconds"), "symbol": symbol, "side": side,
                         "notional_usd": notional if notional is not None else "",
                         "qty": qty if qty is not None else "", "reason": reason,
                         "order_id": oid, "status": status})
            amount = f"${notional:,.2f}" if notional is not None else f"{qty} وحدة"
            actions.append(f"- {'🟢 شراء' if side == 'buy' else '🔴 بيع'} **{symbol}** {amount} — {reason} → `{status}`")

        # 1) الخروج — كل دقيقة
        for k_, p in list(positions.items()):
            sym = names[k_]
            price, avg = float(p["current_price"]), float(p["avg_entry_price"])
            meta = state["positions"].get(k_)
            if not meta:
                meta = {**cr_meta(avg, "غير معروف", now), "filled": True}
            elif not meta.get("filled"):
                meta = {**cr_meta(avg, meta["setup"], dt.datetime.fromisoformat(meta["opened"])), "filled": True}
            reason, meta = cr_check_exit(meta, price, now)
            if reason:
                pnl = (price - meta["entry"]) * float(p["qty"])
                res = {} if self.dry else self.b.close(sym)
                record(sym, "sell", f"{reason} (ربح/خسارة ≈ ${pnl:+,.2f} قبل الرسوم)", res, qty=p["qty"])
                if reason.startswith("وقف خسارة"):
                    state["last_stop"][k_] = now.isoformat(timespec="seconds")
                state["positions"].pop(k_, None)
                del positions[k_]
            else:
                state["positions"][k_] = meta
        for k_ in list(state["positions"]):
            m = state["positions"][k_]
            opened = dt.datetime.fromisoformat(m["opened"])
            if k_ not in positions and (m.get("filled") or now - opened > dt.timedelta(minutes=10)):
                state["positions"].pop(k_)

        # 2) الدخول — مع كل شمعة 5 دقائق جديدة
        slot = now.strftime("%H:") + f"{now.minute // 5 * 5:02d}"
        if config.CR_NEW_ENTRIES and (self.dry or slot != self.last_scan):
            self.last_scan = slot
            invested = sum(float(p["market_value"]) for p in positions.values())
            room = min(config.CRYPTO_BUDGET_USD - invested, float(acct.get("non_marginable_buying_power")
                                                                  or acct["cash"]))
            free = [c for c in config.CRYPTO_TRADE if key(c) not in positions]
            can_open = (len(positions) < config.CR_MAX_OPEN and state["new_today"] < config.CR_MAX_NEW_PER_DAY
                        and room >= 10)
            if (can_open or self.dry) and free:
                start = (now - dt.timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
                bars = self.b.crypto_bars(free, start)
                cutoff = now - dt.timedelta(minutes=5)
                sigs = []
                for c in free:
                    last_stop = state["last_stop"].get(key(c))
                    if last_stop and now - dt.datetime.fromisoformat(last_stop) < dt.timedelta(
                            minutes=config.CR_COOLDOWN_MIN):
                        continue
                    done = [b for t, b in bars.get(c, [])
                            if dt.datetime.fromisoformat(t.replace("Z", "+00:00")) <= cutoff]
                    sig = evaluate_crypto(c, done)
                    if sig:
                        sigs.append(sig)
                for sig in sorted(sigs, key=lambda x: x.score, reverse=True):
                    if not can_open and not self.dry:
                        break
                    size = round(min(config.CR_POSITION_USD, room), 2)
                    if size < 10:
                        break
                    res = {} if self.dry else self.b.buy(sig.symbol, size)
                    record(sig.symbol, "buy", f"{sig.setup}: {sig.reason}", res, notional=size)
                    if not self.dry and res.get("id"):
                        state["positions"][key(sig.symbol)] = cr_meta(sig.price, sig.setup, now)
                        state["new_today"] += 1
                    room -= size
                    can_open = len(positions) + 1 < config.CR_MAX_OPEN and room >= 10

        if not self.dry and json.dumps(state, sort_keys=True) != before:
            save_state(state)
        if rows and not self.dry:
            log_trades(rows)
        self.state, self.positions, self.today = state, positions, today
        self.lines += actions
        return actions

    def report(self, now: dt.datetime) -> str:
        st_, pos = self.state, self.positions
        mv = sum(float(p["market_value"]) for p in pos.values())
        lines = [f"# تقرير العملات الرقمية — {now:%Y-%m-%d %H:%M} UTC", "",
                 f"- المبلغ المخصص: ${config.CRYPTO_BUDGET_USD:,.0f} · المستثمر الآن: ${mv:,.2f} · "
                 f"صفقات اليوم: {st_.get('new_today', 0)} من {config.CR_MAX_NEW_PER_DAY}", "",
                 "| العملة | النوع | الدخول | الآن | الوقف | الهدف | ربح/خسارة |",
                 "|---|---|---:|---:|---:|---:|---:|"]
        for k_, p in pos.items():
            m = st_["positions"].get(k_, {})
            if m:
                lines.append(f"| {p['symbol']} | {m['setup']} | {m['entry']:,.2f} | {float(p['current_price']):,.2f} | "
                             f"{m['stop']:,.2f} | {m['target']:,.2f} | {float(p.get('unrealized_plpc') or 0):+.2%} |")
        if not pos:
            lines.append("| — | لا صفقات مفتوحة | | | | | |")
        today_rows = []
        if TRADES_CSV.exists():
            with TRADES_CSV.open(encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if r["date_utc"].startswith(now.strftime("%Y-%m-%d")):
                        side = "🟢 شراء" if r["side"] == "buy" else "🔴 بيع"
                        amt = f"${float(r['notional_usd']):,.2f}" if r["notional_usd"] else f"{r['qty']} وحدة"
                        today_rows.append(f"- {r['date_utc'][11:16]} {side} **{r['symbol']}** {amt} — {r['reason']}")
        lines += ["", "## صفقات اليوم (UTC)"] + (today_rows or ["- لا صفقات بعد."])
        lines += ["", "_حساب تجريبي. العملات الرقمية شديدة التقلب، وفيها خلاف شرعي بين العلماء؛ "
                      "التداول هنا شراء فعلي بلا رافعة ولا فوائد. لا يوجد ضمان ربح._"]
        return "\n".join(lines) + "\n"


def git_save(message: str) -> None:
    files = [f for f in ("crypto_trades.csv", "crypto_report.md", "crypto_state.json") if (ROOT / f).exists()]
    if not files:
        return
    run = lambda *a: subprocess.run(a, cwd=ROOT, capture_output=True, text=True)  # noqa: E731
    run("git", "add", *files)
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", message)
    for _ in range(3):
        run("git", "pull", "--rebase", "-q")
        if run("git", "push", "-q").returncode == 0:
            return
        time.sleep(5)


def redispatch() -> None:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if token and repo:
        requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/crypto.yml/dispatches",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"ref": "main"}, timeout=30)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    t = CryptoTrader(Broker(), dry=args.dry_run)
    if not args.loop:
        now = dt.datetime.now(dt.timezone.utc)
        t.run_once(now)
        text = t.report(now)
        if not args.dry_run:
            REPORT_MD.write_text(text, encoding="utf-8")
        print(text)
        return
    started, last_save = time.monotonic(), 0.0
    while True:
        now = dt.datetime.now(dt.timezone.utc)
        try:
            acts = t.run_once(now)
        except Exception as e:  # noqa: BLE001
            print(f"خطأ عابر: {type(e).__name__}: {e}", flush=True)
            time.sleep(60)
            continue
        if acts or time.monotonic() - last_save > 60 * 60:
            REPORT_MD.write_text(t.report(now), encoding="utf-8")
            git_save(f"Crypto {now:%Y-%m-%dT%H:%M}")
            last_save = time.monotonic()
        if time.monotonic() - started > config.DT_LOOP_MAX_MINUTES * 60:
            REPORT_MD.write_text(t.report(now), encoding="utf-8")
            git_save(f"Crypto {now:%Y-%m-%dT%H:%M}")
            redispatch()
            return
        time.sleep(max(5, 60 - (time.monotonic() - started) % 60))


if __name__ == "__main__":
    main()
