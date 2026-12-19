"""مواعيد إعلان أرباح الشركات — من تقويم ناسداك العام المجاني (بلا مفتاح ولا اشتراك).

الهدف: لا ندخل سهماً قبل إعلان أرباحه، ونخرج من السهم المفتوح قبل الإعلان،
لأن الإعلان يسبب فجوات سعرية لا يحمي منها وقف الخسارة (مثل DXCM في 3 ديسمبر).
"""

from __future__ import annotations

import datetime as dt

import requests

URL = "https://api.nasdaq.com/api/calendar/earnings"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}


def next_business_days(start: dt.date, n: int) -> list[dt.date]:
    """يوم البداية + الأيام التالية حتى n يوم تداول (الإثنين–الجمعة)."""
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def fetch_day(day: dt.date, session: requests.Session | None = None) -> dict[str, str]:
    """{الرمز: التوقيت} — التوقيت: time-pre-market أو time-after-hours أو time-not-supplied."""
    s = session or requests
    r = s.get(URL, params={"date": day.isoformat()}, headers=HEADERS, timeout=20)
    r.raise_for_status()
    rows = ((r.json() or {}).get("data") or {}).get("rows") or []
    return {(row.get("symbol") or "").strip().upper(): row.get("time") or "" for row in rows if row.get("symbol")}


def upcoming(today: dt.date, days: int = 6) -> tuple[dict[str, tuple[str, str]], str]:
    """يرجع ({الرمز: (التاريخ، التوقيت)}، ملاحظة). أي فشل لا يوقف المتداول."""
    out: dict[str, tuple[str, str]] = {}
    failed = 0
    with requests.Session() as s:
        for d in next_business_days(today, days):
            try:
                for sym, when in fetch_day(d, s).items():
                    out.setdefault(sym, (d.isoformat(), when))
            except Exception:  # noqa: BLE001
                failed += 1
    if failed == days:
        return {}, "تعذّر جلب تقويم الأرباح اليوم — يعمل المتداول بلا فلتر الأرباح."
    note = f"تقويم الأرباح: {len(out)} شركة تعلن خلال {days} أيام تداول"
    if failed:
        note += f" (تعذّر {failed} يوم)"
    return out, note + "."


def label(date: str, when: str) -> str:
    t = {"time-pre-market": "قبل الافتتاح", "time-after-hours": "بعد الإغلاق"}.get(when, "")
    return f"أرباح {date}" + (f" {t}" if t else "")


def must_exit_before(date: str, when: str, today: dt.date) -> bool:
    """هل يجب إغلاق المركز اليوم قبل الإغلاق؟ نعم إذا كان الإعلان بعد إغلاق اليوم أو قبل افتتاح يوم التداول التالي."""
    d = dt.date.fromisoformat(date)
    nxt = next_business_days(today + dt.timedelta(days=1), 1)[0]
    if d == today:
        return when != "time-pre-market"        # بعد الإغلاق أو غير محدد → نخرج اليوم
    return d == nxt and when != "time-after-hours"   # قبل افتتاح الغد أو غير محدد
