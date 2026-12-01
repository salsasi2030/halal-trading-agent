"""التنبيهات والتقرير اليومي بالبريد — من الكود مباشرة، بلا ذكاء اصطناعي.

يعمل فقط إذا أُضيف في GitHub Secrets:
  GMAIL_APP_PASSWORD  كلمة مرور التطبيق (App Password) من إعدادات حساب Google
  GMAIL_USER          (اختياري) عنوان Gmail المرسِل، والافتراضي DEFAULT_EMAIL
  ALERT_TO            (اختياري) المستلم، والافتراضي هو المرسِل
بدونها لا يُرسل شيء ولا يتوقف المتداول.
"""

from __future__ import annotations

import html
import os
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText


DEFAULT_EMAIL = "salsasi2030@gmail.com"

STYLE = 'dir="rtl" style="font-family:Tahoma,Arial,sans-serif;font-size:14px;line-height:1.7"'


def enabled() -> bool:
    return bool(os.environ.get("GMAIL_APP_PASSWORD"))


def send(subject: str, text: str, html_body: str | None = None) -> bool:
    """يرسل بريداً؛ يعيد True عند النجاح. أي خطأ يُطبع ولا يوقف التشغيل."""
    if not enabled():
        return False
    user = os.environ.get("GMAIL_USER") or DEFAULT_EMAIL
    pwd = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "")
    to = os.environ.get("ALERT_TO") or user
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html_body or f"<div {STYLE}>{html.escape(text)}</div>".replace("\n", "<br>"),
                        "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pwd)
            s.send_message(msg)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"تعذّر إرسال البريد: {type(e).__name__}: {e}", flush=True)
        return False


def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`(.+?)`", r"\1", s)
    s = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r'<span style="color:#888;font-size:12px">\1</span>', s)
    return s


def md_to_html(md: str) -> str:
    """محوّل بسيط لتقرير latest_report.md: عناوين، نقاط، جداول، وتلوين الربح والخسارة."""
    out, table = [], []

    def flush_table():
        if not table:
            return
        rows = [r for r in table if not re.fullmatch(r"\|[\s\-:|]+\|", r)]
        cells = [[c.strip() for c in r.strip("|").split("|")] for r in rows]
        h = '<table style="border-collapse:collapse;margin:6px 0">'
        for i, row in enumerate(cells):
            tag = "th" if i == 0 else "td"
            tds = []
            for c in row:
                color = ""
                if i and re.fullmatch(r"[+-]\d.*%", c):
                    color = "color:#0a7d32;" if c.startswith("+") else "color:#c0392b;"
                tds.append(f'<{tag} style="border:1px solid #ddd;padding:4px 8px;{color}">{_inline(c)}</{tag}>')
            h += "<tr>" + "".join(tds) + "</tr>"
        out.append(h + "</table>")
        table.clear()

    for line in md.splitlines():
        if line.startswith("|"):
            table.append(line)
            continue
        flush_table()
        if line.startswith("# "):
            out.append(f"<h2>{_inline(line[2:])}</h2>")
        elif line.startswith("## "):
            out.append(f"<h3>{_inline(line[3:])}</h3>")
        elif line.startswith("- "):
            out.append(f"<div>• {_inline(line[2:])}</div>")
        elif line.strip():
            out.append(f"<p>{_inline(line)}</p>")
    flush_table()
    return f"<div {STYLE}>" + "\n".join(out) + "</div>"


if __name__ == "__main__":   # بريد تجريبي: python -m agent.notify
    import sys
    if not enabled():
        print("GMAIL_APP_PASSWORD غير موجود في أسرار المستودع.")
        sys.exit(1)
    ok = send("تجربة: تنبيهات المتداول الحلال تعمل",
              "هذا بريد تجريبي من GitHub. إذا وصلك فالتنبيهات والتقرير اليومي سيصلانك تلقائياً.")
    print("أُرسل البريد التجريبي." if ok else "فشل الإرسال — راجع كلمة مرور التطبيق.")
    sys.exit(0 if ok else 1)
