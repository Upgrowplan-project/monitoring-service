"""[27.12.2026 · owner «заявки в Telegram делай»] Every website form request also goes to the owner's Telegram.

Was: the request reached the owner only by email through Brevo. After the move to Hetzner (01.12) Brevo refused every call
from the new server address («unrecognised IP address»), so both December requests stayed in the database with status
db_only and nobody learned about them. Telegram already carries the monitoring alerts, so a broken mail path no longer
hides a request: the message also says whether the email went out.

Plain text (no parse_mode): the visitor's name and message cannot inject markup into the bot message.
"""

import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_TEXT_LIMIT = 4096
MESSAGE_PREVIEW = 1500


def lead_text(name: Optional[str], email: str, message: str, locale: str, email_sent: bool) -> str:
    body = (message or "").strip()
    if len(body) > MESSAGE_PREVIEW:
        body = body[:MESSAGE_PREVIEW].rstrip() + " …"
    mail = "письмо вам ушло" if email_sent else "письмо НЕ ушло — заявка только в базе мониторинга"
    text = (
        f"📩 Заявка с сайта ({locale.upper()})\n"
        f"От: {name or '—'} <{email}>\n"
        f"Почта: {mail}\n\n"
        f"{body}"
    )
    return text[:TELEGRAM_TEXT_LIMIT]


def notify_lead(cfg, name: Optional[str], email: str, message: str, locale: str, email_sent: bool,
                timeout: float = 10.0) -> bool:
    """Send one request to the owner's Telegram. Returns True only on HTTP 200; never raises."""
    token, chat = (cfg.TELEGRAM_BOT_TOKEN or "").strip(), (str(cfg.TELEGRAM_CHAT_ID or "")).strip()
    if not token or not chat:
        logger.warning("[LEAD] Telegram not configured — request not sent to Telegram")
        return False
    try:
        r = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=timeout,
                       json={"chat_id": chat, "text": lead_text(name, email, message, locale, email_sent),
                             "disable_web_page_preview": True})
        if r.status_code == 200:
            return True
        logger.error("[LEAD] Telegram refused the request: %s", r.status_code)
    except Exception as exc:
        logger.error("[LEAD] Telegram send failed: %s", type(exc).__name__)
    return False
