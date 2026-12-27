"""[20.11] AlertManager.send_alert писал «Alert sent successfully» при отказе SMTP (535 Authentication Failed, локальный
прогон 20.11) — журнал зелёный при недоставке. Теперь итог по каналам; Telegram — для critical и warning
(«пора пополнить поставщика» = warning)."""
import asyncio
import logging
from datetime import datetime

from monitoring.alerting import AlertManager
from monitoring.models import SystemAlert


class Cfg:
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, ADMIN_EMAIL = "smtp.x", 587, "u", "p", "a@x"
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = None, None
    ALERT_EMAIL_ENABLED = True          # почта включена явно — проверяем её поведение


def _alert(sev):
    return SystemAlert(severity=sev, service_name="Provider Tavily", message="low", created_at=datetime.utcnow())


def test_smtp_failure_is_not_delivered(monkeypatch, caplog):
    import smtplib

    class Boom:
        def __init__(self, *a, **k):
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication Failed")
    monkeypatch.setattr(smtplib, "SMTP", Boom)
    am = AlertManager()
    am.config = Cfg
    with caplog.at_level(logging.INFO):
        res = asyncio.run(am.send_alert(_alert("warning")))
    assert res == {"email": False}
    assert "NOT delivered" in caplog.text and "Alert delivered" not in caplog.text


def test_warning_goes_to_telegram(monkeypatch):
    am = AlertManager()
    am.config = type("C", (Cfg,), {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"})
    calls = []

    async def email(alert):
        return False

    async def tg(alert):
        calls.append(alert.severity)
        return True
    monkeypatch.setattr(am, "_send_email", email)
    monkeypatch.setattr(am, "_send_telegram", tg)
    assert asyncio.run(am.send_alert(_alert("warning"))) == {"email": False, "telegram": True}
    asyncio.run(am.send_alert(_alert("info")))
    assert calls == ["warning"]                     # info — без Telegram


def test_alert_email_off_by_default(monkeypatch, caplog):
    """[27.12 владелец «почту тревог выключи»] по умолчанию почта тревог не отправляется; Telegram — как прежде;
    тревога info без канала не пишется как «NOT delivered»."""
    from monitoring.config import MonitoringConfig
    assert MonitoringConfig.model_fields["ALERT_EMAIL_ENABLED"].default is False
    am = AlertManager()
    am.config = type("C", (Cfg,), {"ALERT_EMAIL_ENABLED": False, "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"})
    mails = []

    async def email(alert):
        mails.append(alert)
        return True

    async def tg(alert):
        return True
    monkeypatch.setattr(am, "_send_email", email)
    monkeypatch.setattr(am, "_send_telegram", tg)
    assert asyncio.run(am.send_alert(_alert("critical"))) == {"telegram": True}
    with caplog.at_level(logging.INFO):
        assert asyncio.run(am.send_alert(_alert("info"))) == {}
    assert mails == []
    assert "NOT delivered" not in caplog.text and "no channel for info" in caplog.text
