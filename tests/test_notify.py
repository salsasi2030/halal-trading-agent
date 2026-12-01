import datetime as dt

from agent import notify
from agent import daytrade as dtm


def test_send_is_noop_without_secrets(monkeypatch):
    monkeypatch.delenv("GMAIL_USER", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    assert notify.enabled() is False
    assert notify.send("x", "y") is False


def test_md_to_html_table_and_colors():
    md = "# تقرير\n## المحفظة\n- نقطة **مهمة**\n\n| الرمز | ربح |\n|---|---:|\n| AAA | +1.2% |\n| BBB | -0.5% |\n"
    h = notify.md_to_html(md)
    assert 'dir="rtl"' in h and "<h2>" in h and "<b>مهمة</b>" in h
    assert "#0a7d32" in h and "#c0392b" in h and "<table" in h


class FakeBroker:
    pass


def test_alert_once_per_tag(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda s, t, h=None: sent.append(s) or True)
    t = dtm.Trader(FakeBroker())
    t.alert("spy:2026-12-01", "هبوط", ["x"])
    t.alert("spy:2026-12-01", "هبوط", ["x"])
    assert len(sent) == 1


def test_no_alert_in_dry_or_report(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda s, t, h=None: sent.append(s) or True)
    dtm.Trader(FakeBroker(), dry=True).alert("a", "b", [])
    dtm.Trader(FakeBroker(), report_only=True).alert("a", "b", [])
    assert sent == []


def test_daily_email_skipped_without_secrets(monkeypatch):
    monkeypatch.delenv("GMAIL_USER", raising=False)
    assert dtm.email_daily_report(dt.datetime.now(dt.timezone.utc)) is False
