"""[27.12.2026 · владелец «заявки в Telegram делай»] Заявка с формы сайта приходит в Telegram — и когда почта не ушла.
С 01.12 (переезд на Hetzner) Brevo отказывал серверу, обе заявки декабря остались только в базе (status db_only)."""
import importlib
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ln = importlib.import_module("monitoring.lead_notify")


class Cfg:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = "tok", "42"


class Resp:
    def __init__(self, code):
        self.status_code = code


def test_text_says_mail_failed_and_is_plain():
    t = ln.lead_text("<b>Olga</b>", "o@x.io", "Hello <script>", "ru", email_sent=False)
    assert "письмо НЕ ушло" in t and "o@x.io" in t and "<b>Olga</b>" in t and t.startswith("📩 Заявка с сайта (RU)")
    assert "письмо вам ушло" in ln.lead_text(None, "o@x.io", "hi", "en", email_sent=True)


def test_long_message_is_cut():
    t = ln.lead_text("A", "a@x.io", "x" * 4000, "en", True)
    assert len(t) < 1700 and t.endswith(" …")


def test_sends_plain_text_without_markup(monkeypatch):
    sent = {}

    def post(url, json=None, timeout=None):
        sent["url"], sent["json"] = url, json
        return Resp(200)
    monkeypatch.setattr(httpx, "post", post)
    assert ln.notify_lead(Cfg, "Ann", "a@x.io", "hi", "en", False) is True
    assert sent["url"].endswith("/bottok/sendMessage") and sent["json"]["chat_id"] == "42"
    assert "parse_mode" not in sent["json"]                      # имя/текст посетителя не разметка


@pytest.mark.parametrize("behaviour", ["refused", "raises", "no_token"])
def test_failure_returns_false_and_never_raises(monkeypatch, behaviour):
    def post(url, json=None, timeout=None):
        if behaviour == "raises":
            raise httpx.ConnectError("down")
        return Resp(403)
    monkeypatch.setattr(httpx, "post", post)
    cfg = type("C", (), {"TELEGRAM_BOT_TOKEN": None, "TELEGRAM_CHAT_ID": None}) if behaviour == "no_token" else Cfg
    assert ln.notify_lead(cfg, "Ann", "a@x.io", "hi", "en", True) is False


def test_contact_endpoint_saves_then_notifies_even_when_brevo_refuses(monkeypatch):
    """Сценарий формы: Brevo отказал → заявка в базе (db_only), в Telegram ушло «письмо НЕ ушло», ответ сайту 200."""
    monkeypatch.setenv("MONITORING_AUTH_DISABLED", "1")
    import main
    from fastapi.testclient import TestClient
    from monitoring.database import Base, engine, SessionLocal
    from monitoring.models import Email
    Base.metadata.create_all(bind=engine)
    cfg = main.get_config()
    monkeypatch.setattr(cfg, "BREVO_API_KEY", "k", raising=False)
    monkeypatch.setattr(cfg, "TELEGRAM_BOT_TOKEN", "tok", raising=False)
    monkeypatch.setattr(cfg, "TELEGRAM_CHAT_ID", "42", raising=False)

    def brevo_refuses(*a, **k):
        raise httpx.HTTPStatusError("401 unrecognised IP", request=None, response=None)
    monkeypatch.setattr(main, "send_brevo_email", brevo_refuses)
    tg = []

    def notify(c, name, email, message, locale, email_sent):
        db = SessionLocal()                         # к моменту Telegram заявка уже записана в базу
        saved = db.query(Email).filter(Email.subject == "Website contact: Lead27").count()
        db.close()
        tg.append((name, email, email_sent, saved))
        return True
    monkeypatch.setattr(main, "notify_lead", notify)
    monkeypatch.setattr(main.contact_limiter, "allow", lambda ip: True)
    r = TestClient(main.app).post("/api/monitoring/contact",
                                  json={"name": "Lead27", "email": "lead27@example.com", "message": "need a report", "locale": "en"})
    assert r.status_code == 200
    assert tg == [("Lead27", "lead27@example.com", False, 1)]
    db = SessionLocal()
    row = db.query(Email).filter(Email.subject == "Website contact: Lead27").one()
    assert row.status == "db_only"
    db.close()
