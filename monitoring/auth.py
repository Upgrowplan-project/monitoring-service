"""
Авторизация доступа к API мониторинга.

Модель:
- ADMIN-only чтение/действия: валидный JWT (HS512, общий JWT_SECRET с user-service)
  с claim role == ADMIN. Проверяется по подписи, без обращения к user-service.
- Server-to-server ingest (market-research-service → monitoring): отдельный
  заголовок X-Ingest-Token == MONITORING_INGEST_TOKEN.
- Публичные эндпоинты (beacon, оценки, контакт-форма) — без авторизации.
- Read-only для агента-сводки на ноутбуке владельца (15.11 owner «да»): заголовок
  X-Read-Token == MONITORING_READ_TOKEN, только GET и только READ_TOKEN_PREFIXES —
  без списка пользователей, DOCX-артефактов, выгрузки оценок, отладки и любых записей.

Fail-closed (аудит 2026-09, P0): если JWT_SECRET / MONITORING_INGEST_TOKEN не заданы,
охраняемые эндпоинты отвечают 503 — а не открываются. Единственный способ выключить
авторизацию — явный флаг MONITORING_AUTH_DISABLED=1 (только локальная разработка).
"""

import hmac
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# Какие префиксы вообще охраняем.
GUARDED_PREFIXES = ("/api/monitoring", "/api/ratings")

# (METHOD, PATH) — публичные эндпоинты (без токена).
PUBLIC_ENDPOINTS = {
    ("POST", "/api/rating"),
    ("POST", "/api/monitoring/pageview"),
    ("POST", "/api/monitoring/contact"),
    # /api/monitoring/reports/debug: was public — moved behind admin-JWT (audit 2026-09).
}

# Server-to-server ingest (нужен X-Ingest-Token, не admin-JWT).
INGEST_ENDPOINTS = {
    ("POST", "/api/monitoring/reports"),
    ("POST", "/api/monitoring/synthesis-logs"),
    ("POST", "/api/monitoring/bot-crawl"),
    ("POST", "/api/monitoring/events-batch"),  # [25.11] пачка просмотров и заходов роботов с сайта раз в сутки
    ("POST", "/api/monitoring/knowledge"),   # [20.11] база знаний — пишет founder-agent
    ("POST", "/api/monitoring/digests"),     # [20.11] утренняя сводка founder-agent
    ("POST", "/api/monitoring/server-metrics"),  # [01.12] снимок параметров сервера Hetzner от скрипта на сервере
}


# GET-пути, открытые read-токену. Точное совпадение или префикс с «/» — «/api/monitoring/users»
# и «/reports/{id}/artifact» сюда не попадают.
READ_TOKEN_PREFIXES = (
    "/api/monitoring/overview",
    "/api/monitoring/services",
    "/api/monitoring/service/",
    "/api/monitoring/alerts",
    "/api/monitoring/visibility",
    "/api/monitoring/geo",
    "/api/monitoring/stats",
    "/api/monitoring/activity",
    "/api/monitoring/analytics",
    "/api/monitoring/user-stats",
    "/api/monitoring/reports",
    "/api/monitoring/emails",
    "/api/ratings/stats",
    "/api/ratings/timeline",
    "/api/ratings/services",
    "/api/monitoring/providers",      # [20.11] состояние поставщиков — агент, позже MRS перед прогоном
    "/api/monitoring/knowledge",
    "/api/monitoring/knowledge.md",   # [20.11] вся база одним текстом — ссылка для разработки (?key=)
    "/api/monitoring/digests",
    "/api/monitoring/server-metrics",  # [01.12] параметры сервера — агент-сводка
)


def read_token_allows(path: str) -> bool:
    if path.startswith("/api/monitoring/reports/") and (path.endswith("/artifact") or path == "/api/monitoring/reports/debug"):
        return False
    for p in READ_TOKEN_PREFIXES:
        if p.endswith("/"):
            if path.startswith(p):
                return True
        elif path == p or path.startswith(p + "/"):
            return True
    return False


def knowledge_link_ok(key: Optional[str]) -> bool:
    """[20.11] Ключ ссылки на базу знаний (?key=) == KNOWLEDGE_LINK_KEY. Нет переменной — False (fail-closed)."""
    expected = os.getenv("KNOWLEDGE_LINK_KEY")
    return bool(expected and key and hmac.compare_digest(key, expected))


def auth_disabled_explicitly() -> bool:
    """Авторизация выключена ТОЛЬКО явным флагом (dev). Отсутствие секрета ≠ выключено."""
    return os.getenv("MONITORING_AUTH_DISABLED", "").strip() == "1"


def auth_enabled() -> bool:
    return not auth_disabled_explicitly()


def startup_check() -> None:
    """Громко предупредить при старте, если прод-конфигурация неполная."""
    if auth_disabled_explicitly():
        logger.warning("MONITORING_AUTH_DISABLED=1 — авторизация выключена (только для dev!)")
        return
    if not os.getenv("JWT_SECRET"):
        logger.error("JWT_SECRET не задан — admin-эндпоинты будут отвечать 503 (fail-closed)")
    if not os.getenv("MONITORING_INGEST_TOKEN"):
        logger.error("MONITORING_INGEST_TOKEN не задан — ingest-эндпоинты будут отвечать 503 (fail-closed)")


def _verify_admin_token(token: str) -> tuple[bool, bool]:
    """Returns (is_valid_admin, is_expired).

    is_expired=True means the token was valid but timed out → caller should
    return 401 so the frontend refresh-flow kicks in instead of a dead 403.
    """
    secret = os.getenv("JWT_SECRET")
    if not secret:
        return False, False   # fail-closed: без секрета никто не админ
    import jwt  # lazy: PyJWT нужен только когда авторизация включена
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=["HS512"],
            options={"verify_aud": False},
        )
    except jwt.ExpiredSignatureError:
        return False, True   # expired → 401
    except Exception:
        return False, False  # bad signature / malformed → 403
    role = (payload.get("role") or "").upper()
    return role == "ADMIN", False


def decode_user_identity(token: str) -> tuple[Optional[str], Optional[str], bool]:
    """Return (email, role, expired) for a valid site JWT."""
    secret = os.getenv("JWT_SECRET")
    if not secret:
        return None, None, False
    import jwt
    try:
        payload = jwt.decode(token, secret, algorithms=["HS512"], options={"verify_aud": False})
        return payload.get("sub"), (payload.get("role") or "USER").upper(), False
    except jwt.ExpiredSignatureError:
        return None, None, True
    except Exception:
        return None, None, False


def check_request(method: str, path: str, authorization: Optional[str], ingest_token: Optional[str],
                  read_token: Optional[str] = None):
    """
    Возвращает None если запрос разрешён, иначе (status_code, message).
    """
    method = (method or "GET").upper()

    # Не охраняем всё, что вне /api/monitoring и /api/ratings (root, /docs и т.п.).
    if not any(path.startswith(p) for p in GUARDED_PREFIXES):
        return None

    if method == "OPTIONS":  # CORS preflight
        return None

    if not auth_enabled():  # dev: выключено ЯВНЫМ флагом
        return None

    if (method, path) in PUBLIC_ENDPOINTS:
        return None

    if (method, path) in INGEST_ENDPOINTS:
        expected = os.getenv("MONITORING_INGEST_TOKEN")
        if not expected:
            return (503, "Ingest token not configured")  # fail-closed
        if not ingest_token or not hmac.compare_digest(ingest_token, expected):
            return (401, "Invalid ingest token")
        return None

    is_artifact_ingest = method == "POST" and path.startswith("/api/monitoring/reports/") and path.endswith("/artifact")
    if is_artifact_ingest:
        expected = os.getenv("MONITORING_INGEST_TOKEN")
        if not expected:
            return (503, "Ingest token not configured")
        if not ingest_token or not hmac.compare_digest(ingest_token, expected):
            return (401, "Invalid ingest token")
        return None

    # Site accounts may read only their own reports through these endpoints.
    is_owner_read = method == "GET" and (
        path == "/api/monitoring/my-reports"
        or (path.startswith("/api/monitoring/my-reports/") and path.count("/") == 4)
        or (path.startswith("/api/monitoring/my-reports/") and path.count("/") == 5 and path.endswith("/artifact"))
    )
    if is_owner_read:
        if not os.getenv("JWT_SECRET"):
            return (503, "Auth not configured")
        if not authorization or not authorization.startswith("Bearer "):
            return (401, "Missing user token")
        email, role, expired = decode_user_identity(authorization[7:].strip())
        if expired:
            return (401, "Token expired")
        if not email or role not in {"ADMIN", "MANAGER", "USER", "BETA_TESTER"}:
            return (403, "Valid site user required")
        return None

    # Read-токен решает сам и не проваливается в admin-проверку: запрос с ним либо разрешён,
    # либо отклонён явно — чтобы агент видел отказ, а не случайный 401 «нет admin-токена».
    if read_token:
        expected = os.getenv("MONITORING_READ_TOKEN")
        if not expected:
            return (503, "Read token not configured")  # fail-closed
        if not hmac.compare_digest(read_token, expected):
            return (401, "Invalid read token")
        if method != "GET" or not read_token_allows(path):
            return (403, "Read token does not allow this request")
        return None

    # Остальное под /api/monitoring и /api/ratings — только ADMIN.
    if not os.getenv("JWT_SECRET"):
        return (503, "Auth not configured")  # fail-closed
    if not authorization or not authorization.startswith("Bearer "):
        return (401, "Missing admin token")
    ok, expired = _verify_admin_token(authorization[7:].strip())
    if not ok:
        # Expired token → 401 so the frontend auto-refresh triggers.
        # Wrong role / bad signature → 403.
        return (401, "Token expired") if expired else (403, "Admin access required")
    return None


def verify_ws_token(token: Optional[str]) -> bool:
    """Для WebSocket: пускаем если auth выключен ЯВНО или токен — валидный admin-JWT."""
    if not auth_enabled():
        return True
    if not token or not os.getenv("JWT_SECRET"):
        return False
    ok, _ = _verify_admin_token(token)
    return ok
