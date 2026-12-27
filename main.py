from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends, HTTPException, Request, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import and_, desc, func, not_, or_, text
from datetime import datetime, timedelta
from typing import List, Optional
import asyncio
import logging
import json

from monitoring import (
    get_db,
    init_db,
    ServiceHealth,
    UserActivity,
    SystemAlert,
    get_config,
    check_all_services,
    Email,
    EmailAttachment,
    SynthesisLog,
    ResearchReport,
    UserRating,
    WebEvent,
)
from monitoring.models import GeoCheck, BotCrawlEvent
from monitoring.ai_referrals import classify_ai_source, build_ai_referrals
from monitoring.web_analytics_privacy import sanitize_analytics_path, sanitize_analytics_url
from monitoring.ratings_api import router as ratings_router
from monitoring import auth as mon_auth
from monitoring.contact_guard import ContactIn, contact_limiter, client_ip
from monitoring.brevo_mailer import send_brevo_email
from monitoring.lead_notify import notify_lead
from monitoring.contact_email import build_contact_auto_reply, resolve_contact_locale
from fastapi.responses import JSONResponse

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Создание FastAPI app
app = FastAPI(
    title="Upgrowplan Monitoring API",
    description="API для мониторинга здоровья всех сервисов Upgrowplan",
    version="1.0.0"
)

# Подключаем роутеры
app.include_router(ratings_router)

# Получаем конфигурацию
config = get_config()

# Auth middleware: ADMIN-JWT на чтение, X-Ingest-Token на ingest, публичные —
# открыты (см. monitoring/auth.py). Регистрируется ДО CORS, чтобы CORS остался
# внешним слоем и проставлял заголовки даже на ответах 401/403.
from starlette.middleware.base import BaseHTTPMiddleware


async def _auth_dispatch(request, call_next):
    # [20.11 · владелец «адрес базы знаний для разработки»] отдельный ключ ссылки KNOWLEDGE_LINK_KEY открывает ТОЛЬКО чтение
    # базы знаний (не пароль на чтение: тот открывает и письма, и отчёты); нет ключа в окружении — ссылка не работает
    if request.method == "GET" and request.url.path.startswith("/api/monitoring/knowledge") \
            and mon_auth.knowledge_link_ok(request.query_params.get("key")):
        return await call_next(request)
    verdict = mon_auth.check_request(
        request.method,
        request.url.path,
        request.headers.get("authorization"),
        request.headers.get("x-ingest-token"),
        request.headers.get("x-read-token"),
    )
    if verdict is not None:
        code, msg = verdict
        return JSONResponse(status_code=code, content={"detail": msg})
    return await call_next(request)


app.add_middleware(BaseHTTPMiddleware, dispatch=_auth_dispatch)
mon_auth.startup_check()  # fail-closed: без секретов — 503, не открытые данные


class UserStatusUpdate(BaseModel):
    active: bool

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        config.FRONTEND_URL,
        "https://www.upgrowplan.com",
        "https://upgrowplan.com",
        "http://localhost:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Инициализация БД при старте
@app.on_event("startup")
async def startup_event():
    """Инициализация при старте приложения"""
    logger.info("Initializing database...")
    init_db()
    # Запускаем встроенный планировщик (health-проверки, Redis, IMAP-почта),
    # т.к. в проде нет отдельных worker/beat дайно.
    try:
        from monitoring.scheduler import scheduler
        scheduler.start(config)
    except Exception as e:
        logger.error(f"Failed to start in-process scheduler: {e}")
    logger.info("Application started successfully")


@app.on_event("shutdown")
async def shutdown_event():
    """Корректная остановка планировщика."""
    try:
        from monitoring.scheduler import scheduler
        await scheduler.stop()
    except Exception as e:
        logger.error(f"Error stopping scheduler: {e}")


# WebSocket для real-time обновлений
class ConnectionManager:
    """Менеджер WebSocket соединений"""
    
    def __init__(self):
        self.active_connections: List[WebSocket] = []
    
    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        logger.info(f"WebSocket connected. Total connections: {len(self.active_connections)}")
    
    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)
        logger.info(f"WebSocket disconnected. Total connections: {len(self.active_connections)}")
    
    async def broadcast(self, message: dict):
        """Отправка сообщения всем подключенным клиентам"""
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except Exception as e:
                logger.error(f"Error sending message to websocket: {e}")


manager = ConnectionManager()


@app.websocket("/ws/monitoring")
async def websocket_endpoint(websocket: WebSocket, db: Session = Depends(get_db)):
    """WebSocket endpoint для real-time обновлений (требует admin-токен в ?token=)"""
    if not mon_auth.verify_ws_token(websocket.query_params.get("token")):
        await websocket.close(code=1008)  # policy violation
        return
    await manager.connect(websocket)
    try:
        while True:
            # Отправляем обновления каждые 5 секунд
            data = await get_monitoring_snapshot(db)
            await websocket.send_json(data)
            await asyncio.sleep(5)
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        manager.disconnect(websocket)


async def get_monitoring_snapshot(db: Session) -> dict:
    """Получение текущего снимка состояния системы"""
    
    # Последние статусы всех сервисов
    subquery = (
        db.query(
            ServiceHealth.service_name,
            func.max(ServiceHealth.last_checked).label('max_checked')
        )
        .group_by(ServiceHealth.service_name)
        .subquery()
    )
    
    services = db.query(ServiceHealth).join(
        subquery,
        (ServiceHealth.service_name == subquery.c.service_name) &
        (ServiceHealth.last_checked == subquery.c.max_checked)
    ).all()
    
    # Активные алерты
    active_alerts = db.query(SystemAlert).filter(
        SystemAlert.resolved == False
    ).order_by(SystemAlert.created_at.desc()).limit(10).all()
    
    # Статистика за последние 24 часа
    yesterday = datetime.utcnow() - timedelta(days=1)
    recent_activity = db.query(UserActivity).filter(
        UserActivity.timestamp >= yesterday
    ).all()

    # Последние этапные логи генерации бизнес-планов (если таблица доступна)
    recent_generation_logs = []
    try:
        rows = db.execute(
            text(
                """
                SELECT session_id, created_at, level, source, stage, progress, message
                FROM synthesis_logs
                WHERE service_name = :service_name
                ORDER BY created_at DESC
                LIMIT 15
                """
            ),
            {"service_name": "social-plan-master"},
        ).mappings().all()
        recent_generation_logs = [
            {
                "session_id": r["session_id"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "level": r["level"],
                "source": r["source"],
                "stage": r["stage"],
                "progress": float(r["progress"]) if r["progress"] is not None else None,
                "message": r["message"],
            }
            for r in rows
        ]
    except Exception:
        # Если таблица ещё не создана — не ломаем основной мониторинг.
        recent_generation_logs = []
    
    return {
        "timestamp": datetime.utcnow().isoformat(),
        "services": [
            {
                "name": s.service_name,
                "type": s.service_type,
                "status": s.status,
                "response_time": s.response_time,
                "last_checked": s.last_checked.isoformat(),
                "error": s.error_message,
                "additional_info": s.additional_info
            } for s in services
        ],
        "alerts": [
            {
                "id": a.id,
                "severity": a.severity,
                "service": a.service_name,
                "message": a.message,
                "created_at": a.created_at.isoformat()
            } for a in active_alerts
        ],
        "activity": {
            "total_users_24h": sum(a.active_users for a in recent_activity),
            "total_requests_24h": sum(a.total_requests for a in recent_activity),
            "avg_response_time": (
                sum(a.avg_response_time for a in recent_activity) / len(recent_activity)
                if recent_activity else 0
            )
        },
        "emails": [
            {
                "id": e.id,
                "subject": e.subject,
                "from": e.from_addr,
                "to": e.to_addr,
                "status": e.status,
                "received_at": e.received_at.isoformat() if e.received_at else None
            } for e in db.query(Email).order_by(Email.received_at.desc()).limit(10)
        ],
        "recent_generation_logs": recent_generation_logs,
        "overall_health": calculate_overall_health(services)
    }


def calculate_overall_health(services: List[ServiceHealth]) -> str:
    """Рассчитываем общее здоровье системы"""
    if not services:
        return "unknown"
    
    statuses = [s.status for s in services]
    down_count = statuses.count("down")
    degraded_count = statuses.count("degraded")
    
    if down_count > 0:
        return "critical"
    elif degraded_count > 0:
        return "degraded"
    else:
        return "healthy"


# API Endpoints

@app.get("/")
async def root():
    """Главная страница API"""
    return {
        "name": "Upgrowplan Monitoring API",
        "version": "1.0.0",
        "status": "operational"
    }


@app.get("/api/monitoring/overview")
async def get_overview(db: Session = Depends(get_db)):
    """
    Получение общего обзора состояния системы

    Returns:
        Dict с информацией о всех сервисах, алертах и активности
    """
    return await get_monitoring_snapshot(db)


# ── Visibility Monitor V1 (реальные метрики поиска: GSC + Bing) ───────────────
# Под /api/monitoring/* → авто-защита admin-JWT существующим middleware.

@app.get("/api/monitoring/visibility/timeseries")
async def visibility_timeseries(days: int = 30, db: Session = Depends(get_db)):
    """Дневной ряд impressions/clicks/CTR/позиции по источникам (google, bing)."""
    from monitoring.models import SearchMetric

    cutoff = datetime.utcnow() - timedelta(days=days)
    rows = (
        db.query(SearchMetric)
        .filter(SearchMetric.dimension == "total", SearchMetric.date >= cutoff)
        .order_by(SearchMetric.date.asc())
        .all()
    )
    out: dict = {"google": [], "bing": []}
    for r in rows:
        out.setdefault(r.source, []).append({
            "date": r.date.date().isoformat(),
            "impressions": r.impressions,
            "clicks": r.clicks,
            "ctr": r.ctr,
            "position": r.position,
        })
    return out


@app.get("/api/monitoring/visibility/top")
async def visibility_top(
    source: str = "google", dimension: str = "query", limit: int = 25,
    db: Session = Depends(get_db),
):
    """Топ запросов/страниц источника по показам."""
    from monitoring.models import SearchMetric

    rows = (
        db.query(SearchMetric)
        .filter(SearchMetric.source == source, SearchMetric.dimension == dimension)
        .order_by(SearchMetric.impressions.desc())
        .limit(min(limit, 200))
        .all()
    )
    return [
        {"key": r.key, "impressions": r.impressions, "clicks": r.clicks,
         "ctr": r.ctr, "position": r.position}
        for r in rows
    ]


@app.get("/api/monitoring/visibility/summary")
async def visibility_summary(db: Session = Depends(get_db)):
    """Сводка по источникам: суммарные показы/клики/CTR окна + свежесть данных."""
    from monitoring.models import SearchMetric

    out: dict = {}
    for source in ("google", "bing"):
        agg = (
            db.query(
                func.coalesce(func.sum(SearchMetric.impressions), 0),
                func.coalesce(func.sum(SearchMetric.clicks), 0),
                func.max(SearchMetric.fetched_at),
            )
            .filter(SearchMetric.source == source, SearchMetric.dimension == "total")
            .first()
        )
        impressions = int(agg[0] or 0)
        clicks = int(agg[1] or 0)
        out[source] = {
            "impressions": impressions,
            "clicks": clicks,
            "ctr": (clicks / impressions) if impressions else 0.0,
            "last_fetched": agg[2].isoformat() if agg[2] else None,
        }
    return out


@app.post("/api/monitoring/visibility/scan")
async def visibility_scan_now():
    """Запустить скан немедленно (для кнопки 'Scan now' во вкладке)."""
    import asyncio
    from monitoring.tasks import visibility_scan_task

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, visibility_scan_task)
    return {"status": "ok", "result": result}


_INDEX_STATUS_CACHE: dict = {}  # url → (время, ответ); память процесса, после перезапуска спрашиваем заново
INDEX_STATUS_MAX_URLS = 100


@app.get("/api/monitoring/visibility/index-status")
async def visibility_index_status(urls: str, cache_hours: float = 12):
    """[19.12.2026 · владелец «Г»] В индексе ли Google каждая страница: URL Inspection API Search Console.
    urls — адреса через запятую (до 100 за раз, только этот сайт). Ответ Google хранится cache_hours (лимит Google —
    2000 адресов в сутки). Отказ по адресу виден строкой error, а не «в индексе»."""
    from monitoring.visibility import gsc_client

    cfg = get_config()
    site = getattr(cfg, "VISIBILITY_SITE_URL", None) or "https://www.upgrowplan.com/"
    host = site.split("//", 1)[-1].split("/", 1)[0]
    asked = [u.strip() for u in urls.split(",") if u.strip()]
    if len(asked) > INDEX_STATUS_MAX_URLS:
        raise HTTPException(status_code=400, detail=f"не больше {INDEX_STATUS_MAX_URLS} адресов за раз")
    foreign = [u for u in asked if u.split("//", 1)[-1].split("/", 1)[0] != host]
    if foreign:
        raise HTTPException(status_code=400, detail=f"чужие адреса: {foreign[:3]}")
    now = datetime.utcnow()
    fresh = {u: _INDEX_STATUS_CACHE[u][1] for u in asked
             if u in _INDEX_STATUS_CACHE and now - _INDEX_STATUS_CACHE[u][0] < timedelta(hours=cache_hours)}
    todo = [u for u in asked if u not in fresh]
    if todo:
        loop = asyncio.get_running_loop()
        token = await loop.run_in_executor(None, gsc_client.access_token, cfg)
        rows = await loop.run_in_executor(None, gsc_client.inspect_urls, todo, site, token)
        for r in rows:
            if not r.get("error"):  # ошибку не кэшируем — следующий запрос спросит заново
                _INDEX_STATUS_CACHE[r["url"]] = (now, r)
            fresh[r["url"]] = r
    items = [fresh[u] for u in asked]
    by = {}
    for r in items:
        key = r.get("coverage") or ("ошибка" if r.get("error") else "нет данных")
        by[key] = by.get(key, 0) + 1
    return {"site": site, "checked_at": now.isoformat(timespec="seconds"), "asked": len(asked),
            "from_cache": len(asked) - len(todo), "indexed": sum(1 for r in items if r.get("verdict") == "PASS"),
            "errors": sum(1 for r in items if r.get("error")), "by_coverage": by, "items": items}


@app.get("/api/monitoring/geo")
async def geo_results(limit: int = 300, db: Session = Depends(get_db)):
    """GEO Visibility: последние результаты проверки упоминаний бренда в нейросетях."""
    rows = (
        db.query(GeoCheck)
        .order_by(GeoCheck.created_at.desc())
        .limit(limit)
        .all()
    )
    def is_error(row: GeoCheck) -> bool:
        return (row.excerpt or "").startswith("[ERROR:") or (row.response_text or "").startswith("[ERROR:")

    # [29.10 · owner «5»] a question that names the brand («Что такое Upgrowplan?») is «mentioned» by any answer,
    # even «no such service is known» — such rows are flagged and kept out of the mention share
    brand = (getattr(get_config(), "GEO_BRAND", "upgrowplan") or "upgrowplan").lower()

    def brand_in_query(row: GeoCheck) -> bool:
        return brand in (row.query or "").lower()

    visible_rows = [row for row in rows if not is_error(row)]
    error_rows = [row for row in rows if is_error(row)]
    items = [
        {
            "id": r.id,
            "llm": r.llm,
            "query": r.query,
            "brand_in_query": brand_in_query(r),
            "mentioned": r.mentioned,
            "position": r.position,
            "excerpt": r.excerpt,
            "auto": r.auto,
            "cited": r.cited,                       # [21.11] ответ ссылается на upgrowplan.com
            "sources": (r.sources or [])[:10],
            "created_at": r.created_at.isoformat(),
        }
        for r in visible_rows
    ]
    error_items = [
        {
            "id": r.id,
            "llm": r.llm,
            "query": r.query,
            "excerpt": r.excerpt or r.response_text,
            "created_at": r.created_at.isoformat(),
        }
        for r in error_rows
    ]
    # Сводка по LLM — error-записи не учитываются в проценте
    from collections import defaultdict
    summary: dict = defaultdict(lambda: {"total": 0, "mentioned": 0, "errors": 0, "last_check": None,
                                         "brand_query_total": 0, "brand_query_mentioned": 0, "cited": 0,
                                         "with_search": False})
    for r in rows:
        s = summary[r.llm]
        if is_error(r):
            s["errors"] += 1
        elif brand_in_query(r):
            s["brand_query_total"] += 1
            if r.mentioned:
                s["brand_query_mentioned"] += 1
        else:
            s["total"] += 1
            if r.mentioned:
                s["mentioned"] += 1
        if not is_error(r) and r.cited:
            s["cited"] += 1
        s["with_search"] = r.llm.endswith("_search")
        if s["last_check"] is None or r.created_at.isoformat() > s["last_check"]:
            s["last_check"] = r.created_at.isoformat()
    return {"items": items, "error_items": error_items, "summary": dict(summary)}


@app.post("/api/monitoring/geo/scan")
async def geo_scan_now(background_tasks: BackgroundTasks):
    """Запускает GEO-скан в фоне, сразу возвращает ответ (Heroku H12 prevention)."""
    from monitoring.tasks import geo_visibility_task
    # the button scans even if the automatic daily scan already ran
    background_tasks.add_task(geo_visibility_task, force=True)
    return {"status": "started", "message": "Скан запущен в фоне (~60–90 сек). Данные появятся после завершения."}


@app.post("/api/monitoring/geo/manual")
async def geo_manual(body: dict, db: Session = Depends(get_db)):
    """Сохранить результат ручной проверки (вставить ответ из ChatGPT / Perplexity / etc)."""
    cfg = get_config()
    brand = getattr(cfg, "GEO_BRAND", "upgrowplan")
    from monitoring.tasks import _extract_mention
    text = body.get("response_text", "")
    m = _extract_mention(text, brand)
    row = GeoCheck(
        llm=body.get("llm", "manual"),
        query=body.get("query", ""),
        response_text=text[:3000],
        mentioned=m["mentioned"],
        position=m["position"],
        excerpt=m["excerpt"],
        auto=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "mentioned": row.mentioned, "position": row.position, "excerpt": row.excerpt}


@app.get("/api/monitoring/services")
async def get_all_services(db: Session = Depends(get_db)):
    """
    Получение списка всех сервисов с их последними статусами
    """
    subquery = (
        db.query(
            ServiceHealth.service_name,
            func.max(ServiceHealth.last_checked).label('max_checked')
        )
        .group_by(ServiceHealth.service_name)
        .subquery()
    )
    
    services = db.query(ServiceHealth).join(
        subquery,
        (ServiceHealth.service_name == subquery.c.service_name) &
        (ServiceHealth.last_checked == subquery.c.max_checked)
    ).all()
    
    return {
        "services": [
            {
                "name": s.service_name,
                "type": s.service_type,
                "status": s.status,
                "response_time": s.response_time,
                "last_checked": s.last_checked.isoformat(),
                "error": s.error_message,
                "additional_info": s.additional_info
            } for s in services
        ]
    }


@app.get("/api/monitoring/synthesis-logs/sessions")
async def get_synthesis_log_sessions(
    limit: int = 50,
    service_name: str = "social-plan-master",
    db: Session = Depends(get_db),
):
    """
    Список последних сессий генерации с агрегированной информацией по логам.
    """
    try:
        rows = db.execute(
            text(
                """
                SELECT
                    session_id,
                    MAX(created_at) AS last_log_at,
                    MAX(progress) AS max_progress,
                    COUNT(*) AS logs_count,
                    MAX(CASE WHEN level = 'ERROR' THEN 1 ELSE 0 END) AS has_error
                FROM synthesis_logs
                WHERE service_name = :service_name
                GROUP BY session_id
                ORDER BY MAX(created_at) DESC
                LIMIT :limit
                """
            ),
            {"service_name": service_name, "limit": max(1, min(limit, 500))},
        ).mappings().all()
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Не удалось получить список сессий логов: {e}",
        )

    return {
        "service_name": service_name,
        "sessions": [
            {
                "session_id": r["session_id"],
                "last_log_at": r["last_log_at"].isoformat() if r["last_log_at"] else None,
                "max_progress": float(r["max_progress"]) if r["max_progress"] is not None else None,
                "logs_count": int(r["logs_count"] or 0),
                "has_error": bool(r["has_error"]),
            }
            for r in rows
        ],
    }


@app.get("/api/monitoring/synthesis-logs/{session_id}")
async def get_synthesis_logs_by_session(
    session_id: str,
    limit: int = 300,
    level: Optional[str] = None,
    service_name: str = "social-plan-master",
    db: Session = Depends(get_db),
):
    """
    Детальные логи конкретной сессии генерации бизнес-плана.
    """
    where_level = ""
    params = {
        "session_id": session_id,
        "service_name": service_name,
        "limit": max(1, min(limit, 5000)),
    }
    if level:
        where_level = " AND level = :level"
        params["level"] = level.upper()

    try:
        rows = db.execute(
            text(
                f"""
                SELECT id, session_id, created_at, level, source, stage, progress, message, payload_json
                FROM synthesis_logs
                WHERE session_id = :session_id
                  AND service_name = :service_name
                  {where_level}
                ORDER BY created_at ASC
                LIMIT :limit
                """
            ),
            params,
        ).mappings().all()
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Не удалось получить логи сессии: {e}",
        )

    return {
        "session_id": session_id,
        "service_name": service_name,
        "count": len(rows),
        "logs": [
            {
                "id": r["id"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "level": r["level"],
                "source": r["source"],
                "stage": r["stage"],
                "progress": float(r["progress"]) if r["progress"] is not None else None,
                "message": r["message"],
                "payload_json": r["payload_json"],
            }
            for r in rows
        ],
    }


@app.get("/api/monitoring/service/{service_name}/history")
async def get_service_history(
    service_name: str,
    hours: int = 24,
    db: Session = Depends(get_db)
):
    """
    Получение истории метрик для конкретного сервиса
    
    Args:
        service_name: Название сервиса
        hours: Количество часов истории (по умолчанию 24)
    """
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    
    history = db.query(ServiceHealth).filter(
        ServiceHealth.service_name == service_name,
        ServiceHealth.last_checked >= cutoff
    ).order_by(ServiceHealth.last_checked).all()
    
    if not history:
        raise HTTPException(status_code=404, detail=f"Service '{service_name}' not found")
    
    return {
        "service_name": service_name,
        "period_hours": hours,
        "data_points": [
            {
                "timestamp": h.last_checked.isoformat(),
                "status": h.status,
                "response_time": h.response_time,
                "error": h.error_message
            } for h in history
        ]
    }


@app.get("/api/monitoring/alerts")
async def get_alerts(
    resolved: Optional[bool] = None,
    severity: Optional[str] = None,
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """
    Получение списка алертов с фильтрацией
    
    Args:
        resolved: Фильтр по resolved статусу
        severity: Фильтр по severity (info, warning, critical)
        limit: Максимальное количество результатов
    """
    query = db.query(SystemAlert)
    
    if resolved is not None:
        query = query.filter(SystemAlert.resolved == resolved)
    
    if severity:
        query = query.filter(SystemAlert.severity == severity)
    
    alerts = query.order_by(SystemAlert.created_at.desc()).limit(limit).all()
    
    return {
        "alerts": [
            {
                "id": a.id,
                "severity": a.severity,
                "service": a.service_name,
                "message": a.message,
                "created_at": a.created_at.isoformat(),
                "resolved": a.resolved,
                "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
                "resolved_by": a.resolved_by
            } for a in alerts
        ]
    }


@app.post("/api/monitoring/alerts/{alert_id}/resolve")
async def resolve_alert(
    alert_id: int,
    resolved_by: str = "admin",
    db: Session = Depends(get_db)
):
    """
    Отметить алерт как resolved
    
    Args:
        alert_id: ID алерта
        resolved_by: Кто разрешил алерт
    """
    alert = db.query(SystemAlert).filter(SystemAlert.id == alert_id).first()
    
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    
    alert.resolved = True
    alert.resolved_at = datetime.utcnow()
    alert.resolved_by = resolved_by
    db.commit()
    
    return {
        "message": "Alert resolved successfully",
        "alert_id": alert_id
    }


@app.post('/api/monitoring/contact')
async def post_contact(payload: ContactIn, request: Request, db: Session = Depends(get_db)):
    """Приём сообщений с контактной формы: отправка через Brevo API и сохранение в БД"""
    # Публичный адрес: строгая модель полей (ContactIn) + лимит 3 письма/час с одного IP,
    # иначе форма — открытый ретранслятор (авто-ответ уходит на любой указанный адрес).
    if not contact_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail='Too many messages, try again later')
    try:
        name = payload.name
        email_addr = payload.email
        message_text = payload.message

        cfg = get_config()
        subject = f"Website contact: {name or email_addr}"
        from_email = getattr(cfg, 'SMTP_FROM_EMAIL', None) or 'info@upgrowplan.com'
        to_email = cfg.ADMIN_EMAIL or 'naletovd@gmail.com'
        body_text = f"From: {name or ''} <{email_addr}>\n\n{message_text}"

        # Отправка через Brevo HTTP API (работает на Heroku, не требует SMTP-порта)
        brevo_key = (getattr(cfg, 'BREVO_API_KEY', None) or '').strip()
        sent = False
        if brevo_key:
            try:
                send_brevo_email(
                    brevo_key,
                    {
                        "sender": {"name": "Upgrowplan", "email": from_email},
                        "to": [{"email": to_email}],
                        "replyTo": {"email": email_addr},
                        "subject": subject,
                        "textContent": body_text,
                    },
                )
                sent = True
                logger.info(f"Email sent via Brevo API to {to_email}")
            except Exception as e:
                logger.warning(f"Brevo API send failed: {e}. Email saved to DB only.")
        else:
            logger.info("Brevo API key not configured — email saved to DB only")

        # Авто-ответ пользователю на языке локали формы.
        locale = resolve_contact_locale(payload.locale, request.headers.get('referer'))
        is_beta = 'beta' in message_text.lower() or 'бета' in message_text.lower() or 'wishlist' in message_text.lower()
        auto_reply = build_contact_auto_reply(locale, name, is_beta)

        if brevo_key and email_addr:
            try:
                send_brevo_email(
                    brevo_key,
                    {
                        "sender": {"name": "Upgrowplan Team", "email": from_email},
                        "to": [{"email": email_addr}],
                        **auto_reply,
                    },
                )
                logger.info(f"Auto-reply sent to {email_addr}")
            except Exception as e:
                logger.warning(f"Auto-reply send failed: {e}")

        # Сохраняем в БД
        email_row = Email(
            message_id=None,
            direction='outbound',
            source='contact_form',
            subject=subject,
            from_addr=from_email,
            to_addr=to_email,
            body_text=body_text,
            sent_at=datetime.utcnow(),
            status='sent' if sent else 'db_only',
            metadata_json={'reply_to': email_addr}
        )
        db.add(email_row)
        db.commit()

        # [27.12 владелец «заявки в Telegram делай»] после записи в базу: сбой Telegram заявку не теряет
        notify_lead(cfg, name, email_addr, message_text, locale, sent)

        return {'message': 'sent'}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in post_contact: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/api/monitoring/emails')
async def list_emails(limit: int = 50, offset: int = 0, db: Session = Depends(get_db)):
    """Список писем (входящие/исходящие)"""
    query = db.query(Email).order_by(Email.received_at.desc().nullslast(), Email.created_at.desc()).limit(limit).offset(offset)
    rows = query.all()
    items = []
    for r in rows:
        items.append({
            'id': r.id,
            'subject': r.subject,
            'from': r.from_addr,
            'to': r.to_addr,
            'status': r.status,
            'direction': r.direction,
            'source': r.source,
            'received_at': r.received_at.isoformat() if r.received_at else None,
            'created_at': r.created_at.isoformat()
        })
    return { 'items': items }


@app.get('/api/monitoring/emails/{email_id}')
async def get_email(email_id: int, db: Session = Depends(get_db)):
    row = db.query(Email).filter(Email.id == email_id).first()
    if not row:
        raise HTTPException(status_code=404, detail='Email not found')
    # attachments
    attachments = db.query(EmailAttachment).filter(EmailAttachment.email_id == row.id).all()
    return {
        'id': row.id,
        'subject': row.subject,
        'from': row.from_addr,
        'to': row.to_addr,
        'cc': row.cc,
        'body_text': row.body_text,
        'body_html': row.body_html,
        'status': row.status,
        'direction': row.direction,
        'received_at': row.received_at.isoformat() if row.received_at else None,
        'attachments': [ { 'id': a.id, 'filename': a.filename, 'path': a.path } for a in attachments ]
    }


@app.post('/api/monitoring/emails/{email_id}/reply')
async def reply_email(email_id: int, payload: dict, db: Session = Depends(get_db)):
    """Ответить на письмо: отправить через SMTP и сохранить исходящее сообщение"""
    try:
        row = db.query(Email).filter(Email.id == email_id).first()
        if not row:
            raise HTTPException(status_code=404, detail='Email not found')

        body = payload.get('body')
        if not body:
            raise HTTPException(status_code=400, detail='Missing body')

        cfg = get_config()
        from email.message import EmailMessage
        import smtplib

        msg = EmailMessage()
        subj = f"Re: {row.subject or ''}"
        msg['Subject'] = subj
        msg['From'] = cfg.SMTP_USER
        # Получаем адрес для ответа из Reply-To или From
        reply_to = None
        # Попробуем извлечь адрес
        if row.metadata_json and row.metadata_json.get('reply_to'):
            reply_to = row.metadata_json.get('reply_to')
        elif row.from_addr:
            reply_to = row.from_addr
        msg['To'] = reply_to
        msg.set_content(body)

        # Используем MAIL_APP_PASSWORD как fallback
        smtp_password = cfg.SMTP_PASSWORD or cfg.MAIL_APP_PASSWORD
        if not (cfg.SMTP_HOST and cfg.SMTP_USER and smtp_password):
            raise HTTPException(status_code=500, detail='SMTP not configured')

        smtp_port = cfg.SMTP_PORT or 587
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(cfg.SMTP_HOST, smtp_port)
        else:
            server = smtplib.SMTP(cfg.SMTP_HOST, smtp_port)
            server.starttls()
        server.login(cfg.SMTP_USER, smtp_password)
        server.send_message(msg)
        server.quit()

        # Сохраняем исходящее письмо
        email_row = Email(
            direction='outbound',
            source='reply',
            subject=subj,
            from_addr=msg['From'],
            to_addr=msg['To'],
            body_text=body,
            sent_at=datetime.utcnow(),
            status='sent',
            metadata_json={'in_reply_to': row.id}
        )
        db.add(email_row)
        # Обновляем статус оригинала
        row.status = 'read'
        db.commit()

        return {'message': 'sent'}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in reply_email: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monitoring/activity")
async def get_user_activity(
    hours: int = 24,
    db: Session = Depends(get_db)
):
    """
    Получение статистики активности пользователей
    
    Args:
        hours: Период в часах (по умолчанию 24)
    """
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    
    activity = db.query(UserActivity).filter(
        UserActivity.timestamp >= cutoff
    ).order_by(UserActivity.timestamp).all()
    
    return {
        "period_hours": hours,
        "data_points": [
            {
                "timestamp": a.timestamp.isoformat(),
                "active_users": a.active_users,
                "total_requests": a.total_requests,
                "avg_response_time": a.avg_response_time
            } for a in activity
        ],
        "summary": {
            "total_users": sum(a.active_users for a in activity),
            "total_requests": sum(a.total_requests for a in activity),
            "avg_response_time": (
                sum(a.avg_response_time for a in activity) / len(activity)
                if activity else 0
            )
        }
    }


@app.post("/api/monitoring/check-now")
async def trigger_health_check(db: Session = Depends(get_db)):
    """
    Триггер немедленной проверки всех сервисов
    """
    try:
        # runs inside this HTTP request (Heroku cuts it at 30 s) — no wake-up retry here
        results = await check_all_services(config, wake_retry_delay=0)

        # Сохраняем результаты
        for result in results:
            health_record = ServiceHealth(
                service_name=result["service_name"],
                service_type=result["service_type"],
                status=result["status"],
                response_time=result.get("response_time"),
                error_message=result.get("error_message"),
                additional_info=result.get("metadata"),
                last_checked=datetime.utcnow()
            )
            db.add(health_record)
        
        db.commit()
        
        # Отправляем обновление через WebSocket
        snapshot = await get_monitoring_snapshot(db)
        await manager.broadcast(snapshot)
        
        return {
            "message": "Health check completed",
            "services_checked": len(results),
            "results": results
        }
    except Exception as e:
        logger.error(f"Error in manual health check: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monitoring/stats")
async def get_statistics(db: Session = Depends(get_db)):
    """
    Получение общей статистики системы мониторинга
    """
    # Подсчитываем количество проверок
    total_checks = db.query(func.count(ServiceHealth.id)).scalar()
    
    # Подсчитываем количество алертов
    total_alerts = db.query(func.count(SystemAlert.id)).scalar()
    active_alerts = db.query(func.count(SystemAlert.id)).filter(
        SystemAlert.resolved == False
    ).scalar()
    
    # Подсчитываем количество уникальных сервисов
    unique_services = db.query(func.count(func.distinct(ServiceHealth.service_name))).scalar()
    
    return {
        "total_health_checks": total_checks,
        "total_alerts": total_alerts,
        "active_alerts": active_alerts,
        "monitored_services": unique_services,
        "uptime_percentage": 99.9  # Можно рассчитать на основе реальных данных
    }


# ============================================================
# Research Reports & Logs ingestion (market-research-service и др.)
# ============================================================

def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


@app.post("/api/monitoring/reports")
async def ingest_research_report(payload: dict, db: Session = Depends(get_db)):
    """
    Приём готового отчёта от сервиса генерации (market-research-service).

    Идемпотентно по research_id (upsert): повторный POST обновляет запись.
    Тело: { research_id, service_name?, request?, report?, status?,
            duration_seconds?, completed_at? }.
    Краткие поля (product_name/country/...) берутся из request, если переданы.
    """
    research_id = payload.get("research_id") or payload.get("session_id")
    if not research_id:
        raise HTTPException(status_code=400, detail="research_id is required")

    request_json = payload.get("request") or payload.get("request_json") or {}
    report_json = payload.get("report") or payload.get("report_json")
    req = request_json if isinstance(request_json, dict) else {}

    def _g(*keys):
        for k in keys:
            v = req.get(k)
            if v:
                return v if isinstance(v, str) else str(v)
        return None

    try:
        row = (
            db.query(ResearchReport)
            .filter(ResearchReport.research_id == research_id)
            .first()
        )
        if row is None:
            row = ResearchReport(research_id=research_id)
            db.add(row)

        row.service_name = payload.get("service_name") or "market-research-service"
        if payload.get("owner_user_id") is not None:
            row.owner_user_id = int(payload.get("owner_user_id"))
        if payload.get("owner_email"):
            row.owner_email = str(payload.get("owner_email")).strip().lower()[:320]
        row.product_name = _g("product_name", "productName")
        row.country = _g("country")
        row.region = _g("region")
        row.business_type = _g("business_type", "businessType")
        row.product_type = _g("product_type", "productType")
        row.industry = _g("industry")
        row.localization = _g("localization")
        row.report_language = _g("report_language", "reportLanguage")
        row.status = payload.get("status") or "completed"
        ds = payload.get("duration_seconds")
        row.duration_seconds = float(ds) if ds is not None else None
        row.request_json = req or None
        if report_json is not None:
            row.report_json = report_json
        completed_at = _parse_iso(payload.get("completed_at"))
        if completed_at is not None:
            row.completed_at = completed_at
        elif row.completed_at is None and str(row.status or "").lower() in {"completed", "failed", "cancelled"}:
            row.completed_at = datetime.utcnow()

        db.commit()
        db.refresh(row)
        return {"success": True, "id": row.id, "research_id": research_id}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        import traceback
        logger.error(f"Error ingesting research report {research_id}: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/monitoring/synthesis-logs")
async def ingest_synthesis_logs(payload: dict, db: Session = Depends(get_db)):
    """
    Батч-приём этапных логов пайплайна.

    Тело: { service_name?, environment?, session_id?, logs: [
        { session_id?, level?, source?, stage?, progress?, message?, payload_json?, created_at? } ] }
    session_id/service_name можно задать на верхнем уровне как дефолт для всех строк.
    """
    logs = payload.get("logs")
    if not isinstance(logs, list) or not logs:
        raise HTTPException(status_code=400, detail="logs (non-empty list) is required")

    default_service = payload.get("service_name") or "market-research-service"
    default_session = payload.get("session_id")
    default_env = payload.get("environment")

    inserted = 0
    try:
        for entry in logs:
            if not isinstance(entry, dict):
                continue
            session_id = entry.get("session_id") or default_session
            if not session_id:
                continue
            progress = entry.get("progress")
            db.add(
                SynthesisLog(
                    session_id=str(session_id),
                    service_name=entry.get("service_name") or default_service,
                    environment=entry.get("environment") or default_env,
                    created_at=_parse_iso(entry.get("created_at")) or datetime.utcnow(),
                    level=(entry.get("level") or "INFO").upper(),
                    source=(entry.get("source") or "backend"),
                    stage=entry.get("stage"),
                    progress=float(progress) if progress is not None else None,
                    message=entry.get("message"),
                    payload_json=entry.get("payload_json"),
                )
            )
            inserted += 1
        db.commit()
        return {"success": True, "inserted": inserted}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"Error ingesting synthesis logs: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monitoring/reports/debug")
async def debug_research_reports(db: Session = Depends(get_db)):
    """Диагностика: сколько записей в research_reports и synthesis_logs."""
    try:
        from sqlalchemy import func as sa_func
        rr_count = db.query(ResearchReport).count()
        sl_count = db.query(SynthesisLog).count()
        latest = (
            db.query(ResearchReport)
            .order_by(ResearchReport.created_at.desc())
            .limit(3)
            .all()
        )
        # Breakdown synthesis_logs by service_name
        sl_by_service = (
            db.query(SynthesisLog.service_name, sa_func.count(SynthesisLog.id))
            .group_by(SynthesisLog.service_name)
            .all()
        )
        # Last 5 synthesis_logs from MRS specifically
        mrs_logs = (
            db.query(SynthesisLog)
            .filter(SynthesisLog.service_name == "market-research-service")
            .order_by(SynthesisLog.created_at.desc())
            .limit(5)
            .all()
        )
        return {
            "research_reports_total": rr_count,
            "synthesis_logs_total": sl_count,
            "synthesis_logs_by_service": {sn or "null": cnt for sn, cnt in sl_by_service},
            "mrs_synthesis_logs_last5": [
                {
                    "session_id": l.session_id,
                    "message": l.message[:100] if l.message else None,
                    "created_at": l.created_at.isoformat() if l.created_at else None,
                }
                for l in mrs_logs
            ],
            "latest_3": [
                {
                    "research_id": r.research_id,
                    "service_name": r.service_name,
                    "product_name": r.product_name,
                    "status": r.status,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in latest
            ],
        }
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/monitoring/reports")
async def list_research_reports(
    service_name: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Список сохранённых отчётов (краткие карточки) с привязкой оценки по research_id."""
    query = db.query(ResearchReport)
    if service_name:
        query = query.filter(ResearchReport.service_name == service_name)
    rows = (
        query.order_by(ResearchReport.created_at.desc())
        .limit(max(1, min(limit, 500)))
        .offset(max(0, offset))
        .all()
    )

    ids = [r.research_id for r in rows]
    ratings = {}
    if ids:
        for rt in db.query(UserRating).filter(UserRating.session_id.in_(ids)).all():
            ratings[rt.session_id] = rt.overall_rating

    return {
        "service_name": service_name,
        "total": query.count(),
        "reports": [
            {
                "research_id": r.research_id,
                "service_name": r.service_name,
                "owner_user_id": r.owner_user_id,
                "owner_email": r.owner_email,
                "product_name": r.product_name,
                "country": r.country,
                "region": r.region,
                "business_type": r.business_type,
                "product_type": r.product_type,
                "industry": r.industry,
                "localization": r.localization,
                "report_language": r.report_language,
                "status": r.status,
                "duration_seconds": r.duration_seconds,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "rating": ratings.get(r.research_id),
            }
            for r in rows
        ],
    }


@app.get("/api/monitoring/reports/{research_id}")
async def get_research_report(research_id: str, db: Session = Depends(get_db)):
    """Полный отчёт + входной запрос + этапные логи + оценка тестера."""
    row = (
        db.query(ResearchReport)
        .filter(ResearchReport.research_id == research_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Report not found")

    logs = (
        db.query(SynthesisLog)
        .filter(SynthesisLog.session_id == research_id)
        .order_by(SynthesisLog.created_at.asc())
        .limit(5000)
        .all()
    )
    rating = (
        db.query(UserRating)
        .filter(UserRating.session_id == research_id)
        .order_by(UserRating.created_at.desc())
        .first()
    )

    return {
        "research_id": row.research_id,
        "service_name": row.service_name,
        "owner_user_id": row.owner_user_id,
        "owner_email": row.owner_email,
        "product_name": row.product_name,
        "country": row.country,
        "region": row.region,
        "business_type": row.business_type,
        "product_type": row.product_type,
        "industry": row.industry,
        "localization": row.localization,
        "report_language": row.report_language,
        "status": row.status,
        "duration_seconds": row.duration_seconds,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "request": row.request_json,
        "report": row.report_json,
        "artifact_available": bool(row.artifact_docx),
        "artifact_filename": row.artifact_filename,
        "logs": [
            {
                "created_at": l.created_at.isoformat() if l.created_at else None,
                "level": l.level,
                "source": l.source,
                "stage": l.stage,
                "progress": l.progress,
                "message": l.message,
            }
            for l in logs
        ],
        "rating": (
            {
                "overall": rating.overall_rating,
                "clarity": rating.clarity,
                "usefulness": rating.usefulness,
                "accuracy": rating.accuracy,
                "design": rating.design,
                "recommend": rating.recommend,
                "feedback": rating.feedback,
                "created_at": rating.created_at.isoformat() if rating.created_at else None,
            }
            if rating
            else None
        ),
    }


@app.post("/api/monitoring/reports/{research_id}/artifact")
async def ingest_report_artifact(research_id: str, request: Request, db: Session = Depends(get_db)):
    """Persist the canonical DOCX generated by market-research-service."""
    data = await request.body()
    if not data or len(data) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413 if data else 400, detail="Artifact must be between 1 byte and 20 MB")
    row = db.query(ResearchReport).filter(ResearchReport.research_id == research_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Report not found")
    raw_name = request.headers.get("x-artifact-filename", f"{research_id}_report.docx")
    filename = raw_name.replace("\\", "_").replace("/", "_")[:512]
    row.artifact_docx = data
    row.artifact_filename = filename
    row.artifact_mime_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    db.commit()
    return {"success": True, "research_id": research_id, "bytes": len(data)}


@app.get("/api/monitoring/reports/{research_id}/artifact")
async def download_report_artifact(research_id: str, db: Session = Depends(get_db)):
    from fastapi.responses import Response
    row = db.query(ResearchReport).filter(ResearchReport.research_id == research_id).first()
    if row is None or not row.artifact_docx:
        raise HTTPException(status_code=404, detail="Saved document not found")
    return Response(
        content=row.artifact_docx,
        media_type=row.artifact_mime_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{row.artifact_filename or research_id + "_report.docx"}"'},
    )


def _site_user_email(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing user token")
    email, role, expired = mon_auth.decode_user_identity(header[7:].strip())
    if expired:
        raise HTTPException(status_code=401, detail="Token expired")
    if not email or role not in {"ADMIN", "MANAGER", "USER", "BETA_TESTER"}:
        raise HTTPException(status_code=403, detail="Valid site user required")
    return email.strip().lower()


@app.get("/api/monitoring/my-reports")
async def list_my_research_reports(request: Request, limit: int = 50, offset: int = 0, db: Session = Depends(get_db)):
    email = _site_user_email(request)
    query = db.query(ResearchReport).filter(
        ResearchReport.owner_email == email,
        ResearchReport.service_name == "market-research-service",
    )
    rows = query.order_by(ResearchReport.created_at.desc()).limit(max(1, min(limit, 100))).offset(max(0, offset)).all()
    ids = [row.research_id for row in rows]
    ratings = {}
    if ids:
        ratings = {r.session_id: r.overall_rating for r in db.query(UserRating).filter(UserRating.session_id.in_(ids)).all()}
    return {
        "total": query.count(),
        "reports": [{
            "research_id": r.research_id,
            "product_name": r.product_name,
            "country": r.country,
            "region": r.region,
            "status": r.status,
            "duration_seconds": r.duration_seconds,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            "rating": ratings.get(r.research_id),
        } for r in rows],
    }


@app.get("/api/monitoring/my-reports/{research_id}")
async def get_my_research_report(research_id: str, request: Request, db: Session = Depends(get_db)):
    email = _site_user_email(request)
    row = db.query(ResearchReport).filter(
        ResearchReport.research_id == research_id,
        ResearchReport.owner_email == email,
        ResearchReport.service_name == "market-research-service",
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Report not found")
    return await get_research_report(research_id, db)


@app.get("/api/monitoring/my-reports/{research_id}/artifact")
async def download_my_report_artifact(research_id: str, request: Request, db: Session = Depends(get_db)):
    email = _site_user_email(request)
    row = db.query(ResearchReport).filter(
        ResearchReport.research_id == research_id,
        ResearchReport.owner_email == email,
        ResearchReport.service_name == "market-research-service",
    ).first()
    if not row or not row.artifact_docx:
        raise HTTPException(status_code=404, detail="Saved document not found")
    from fastapi.responses import Response
    return Response(
        content=row.artifact_docx,
        media_type=row.artifact_mime_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{row.artifact_filename or research_id + "_report.docx"}"'},
    )


# ============================================================
# Web analytics (posещаемость сайта) — beacon ingest + агрегаты
# ============================================================

def _hash_ip(ip: Optional[str]) -> Optional[str]:
    if not ip:
        return None
    import hashlib
    return hashlib.sha256(f"upgrowplan-salt::{ip}".encode()).hexdigest()[:32]


def _parse_user_agent(ua: str) -> dict:
    """Грубое определение device/browser/os без внешних зависимостей."""
    if not ua:
        return {"device_type": None, "browser": None, "os": None}
    u = ua.lower()
    if any(k in u for k in ("ipad", "tablet")):
        device = "tablet"
    elif any(k in u for k in ("mobi", "iphone", "android")) and "ipad" not in u:
        device = "mobile" if "mobile" in u or "iphone" in u or "android" in u else "desktop"
    else:
        device = "desktop"
    if "edg" in u:
        browser = "Edge"
    elif "opr" in u or "opera" in u:
        browser = "Opera"
    elif "chrome" in u and "chromium" not in u:
        browser = "Chrome"
    elif "firefox" in u:
        browser = "Firefox"
    elif "safari" in u:
        browser = "Safari"
    else:
        browser = "Other"
    if "windows" in u:
        os_name = "Windows"
    elif "android" in u:
        os_name = "Android"
    elif any(k in u for k in ("iphone", "ipad", "ios")):
        os_name = "iOS"
    elif "mac os" in u or "macintosh" in u:
        os_name = "macOS"
    elif "linux" in u:
        os_name = "Linux"
    else:
        os_name = "Other"
    return {"device_type": device, "browser": browser, "os": os_name}


@app.post("/api/monitoring/pageview")
async def ingest_pageview(payload: dict, request: Request, db: Session = Depends(get_db)):
    """
    Приём beacon о просмотре страницы / событии с фронта. Анонимно, без авторизации.
    Тело: { path, referrer?, utm_source?, utm_medium?, utm_campaign?, visitor_id?,
            session_id?, locale?, timezone?, event_type?, event_name?, url? }
    """
    try:
        # IP из заголовков прокси (Heroku/Vercel/CF), берём первый.
        fwd = request.headers.get("x-forwarded-for", "")
        client_ip = (fwd.split(",")[0].strip() if fwd else None) or (
            request.client.host if request.client else None
        )
        country = (
            request.headers.get("x-vercel-ip-country")
            or request.headers.get("cf-ipcountry")
            or None
        )
        ua = request.headers.get("user-agent", "")
        db.add(_web_event_row(payload, ua, _hash_ip(client_ip), country))
        db.commit()
        return {"ok": True}
    except Exception as e:
        db.rollback()
        logger.error(f"Error ingesting pageview: {e}")
        # Beacon должен быть «тихим» — не отдаём 500, чтобы не плодить ошибки в консоли клиента.
        return {"ok": False}


def _web_event_row(payload: dict, ua: str, ip_hash: Optional[str], country: Optional[str],
                   created_at: Optional[datetime] = None) -> WebEvent:
    """Одна строка просмотра — общая для одиночного beacon и пачки с сайта (одни правила обрезки и очистки адресов)."""
    def _clip(v, n):
        return v[:n] if isinstance(v, str) else v

    ua_info = _parse_user_agent(ua or "")
    row = WebEvent(
        event_type=(payload.get("event_type") or "pageview")[:50],
        event_name=_clip(payload.get("event_name"), 120),
        path=_clip(sanitize_analytics_path(payload.get("path")), 1024),
        referrer=_clip(sanitize_analytics_url(payload.get("referrer")), 1024),
        utm_source=_clip(payload.get("utm_source"), 255),
        utm_medium=_clip(payload.get("utm_medium"), 255),
        utm_campaign=_clip(payload.get("utm_campaign"), 255),
        visitor_id=_clip(payload.get("visitor_id"), 64),
        session_id=_clip(payload.get("session_id"), 64),
        device_type=ua_info["device_type"],
        browser=ua_info["browser"],
        os=ua_info["os"],
        locale=_clip(payload.get("locale"), 20),
        timezone=_clip(payload.get("timezone"), 64),
        country=_clip(country, 8),
        ip_hash=_clip(ip_hash, 64),
        user_agent=_clip(ua, 1000),
        locale_url=_clip(sanitize_analytics_url(payload.get("url")), 1024),
    )
    if created_at is not None:
        row.created_at = created_at
    return row


# [25.11 · владелец «давай (а)»] Сайт копит просмотры и заходы ИИ-роботов у себя (Upstash Redis) и раз в сутки шлёт их
# сюда одной пачкой — мониторинг на Eco-дино больше не будится каждым просмотром (7 из 14 пробуждений за 33.7 ч 24–25.11).
# Страна, браузер и отпечаток IP считаются на сайте при приёме просмотра (той же формулой _hash_ip), время — настоящее время
# события. Ошибка записи → 500 и ничего не записано: сайт оставит пачку у себя и повторит в следующие сутки.
EVENTS_BATCH_MAX = 5000


@app.post("/api/monitoring/events-batch")
async def ingest_events_batch(payload: dict, db: Session = Depends(get_db)):
    """Тело: { pageviews: [{...поля beacon..., user_agent, ip_hash, country, created_at}],
               bot_crawls: [{bot_name, bot_raw_ua?, url_path, crawled_at}] }. Требует X-Ingest-Token."""
    pageviews = payload.get("pageviews") or []
    bot_crawls = payload.get("bot_crawls") or []
    if not isinstance(pageviews, list) or not isinstance(bot_crawls, list):
        raise HTTPException(status_code=400, detail="pageviews and bot_crawls must be lists")
    if len(pageviews) + len(bot_crawls) > EVENTS_BATCH_MAX:
        raise HTTPException(status_code=413, detail=f"batch over {EVENTS_BATCH_MAX} events")
    now = datetime.utcnow()
    saved_pv = saved_bot = skipped = 0
    try:
        for ev in pageviews:
            if not isinstance(ev, dict) or not ev.get("path"):
                skipped += 1
                continue
            at = _parse_iso(ev.get("created_at"))
            db.add(_web_event_row(ev, ev.get("user_agent") or "", ev.get("ip_hash"), ev.get("country"),
                                  min(at, now) if at else now))
            saved_pv += 1
        for ev in bot_crawls:
            name = (ev.get("bot_name") or "").strip() if isinstance(ev, dict) else ""
            path = (ev.get("url_path") or "").strip() if isinstance(ev, dict) else ""
            if not name or not path:
                skipped += 1
                continue
            at = _parse_iso(ev.get("crawled_at"))
            db.add(BotCrawlEvent(bot_name=name[:100], bot_raw_ua=ev.get("bot_raw_ua"), url_path=path[:1024],
                                 crawled_at=min(at, now) if at else now))
            saved_bot += 1
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"events-batch ingest error: {e}")
        raise HTTPException(status_code=500, detail="events batch not saved")
    logger.info(f"[EVENTS-BATCH] pageviews {saved_pv}, bot_crawls {saved_bot}, skipped {skipped}")
    return {"ok": True, "pageviews": saved_pv, "bot_crawls": saved_bot, "skipped": skipped}


# Keep the existing all-route totals for product diagnostics, and expose a
# separate public-marketing view for acquisition reporting. This excludes
# account/auth/admin/beta routes and the interactive MRS workbench without
# dropping any events or changing the beta user journey.
MARKETING_EXCLUDED_PREFIXES = (
    "/account", "/ru/account", "/auth", "/ru/auth",
    "/monitoring", "/ru/monitoring", "/api", "/ru/api", "/beta", "/ru/beta",
    "/fin-model", "/ru/fin-model", "/solutions/marketresearch",
    "/ru/solutions/marketresearch",
)


# [25.12.2026 · владелец «старые записи не считать» (INFO.md TODO п.22)] Наши собственные проверки сайта — не посетители.
# Замер 25.12 (web_events): браузер без окна (HeadlessChrome) — 955 просмотров с 26.10, на неделе с 21.12 — 543 из 657;
# сайт, запущенный на ноутбуке, писал в боевую очередь без страны (нет x-vercel-ip-country): с первой записи со страной
# (25.11 19:46 UTC) все записи без страны — с одного адреса, в т.ч. браузер VS Code. С 25.12 08:38 UTC сайт такие визиты
# не записывает (сайт 544fc8a), поэтому окно «без страны» закрыто этой датой: дальше запись без страны — посетитель.
# Данные не удаляются — только не считаются.
OWN_CHECK_NO_COUNTRY_FROM = datetime(2026, 11, 25, 19, 46)
OWN_CHECK_NO_COUNTRY_TO = datetime(2026, 12, 25, 8, 45)


# [26.12.2026 · владелец «роботов надо учитывать отдельно»] Сборщик под видом людей: 14.12 16–18 UTC — 97 «посетителей»,
# у всех часовой пояс America/Los_Angeles и en-US, 86 разных адресов, 4 подписи браузера, каждый открыл ОДНУ страницу и все
# страницы разные, ни одного перехода. Признак «робота» снят с записей с ноября до кода: в одном часе и одном часовом поясе
# ≥ 8 посетителей с одним просмотром за всё время, без перехода и метки, и почти все открыли разные страницы. Так —
# 14.12 (40 и 57) и 16.07 (22); остальные часы — не больше 6. Толпа людей с поста приходит на ОДНУ страницу — не попадает.
# Без часового пояса — не робот (пояс сообщает страница, исполнившая код). Данные не удаляются: такие визиты не
# считаются посетителями и показываются отдельным числом (disguised_robots в /analytics).
ROBOT_BURST_MIN_VISITORS = 8
ROBOT_BURST_MIN_PAGE_SHARE = 0.8


def _disguised_robot_bursts(db: Session) -> list[dict]:
    """Наплывы сборщика под видом людей (правило выше), с идентификаторами посетителей. Кэш на сессию запроса."""
    if "robot_bursts" in db.info:
        return db.info["robot_bursts"]
    singles = (db.query(WebEvent.visitor_id)
               .filter(WebEvent.event_type == "pageview", WebEvent.visitor_id.isnot(None))
               .group_by(WebEvent.visitor_id).having(func.count(WebEvent.id) == 1))
    rows = (db.query(WebEvent.visitor_id, WebEvent.created_at, WebEvent.timezone, WebEvent.path)
            .filter(WebEvent.event_type == "pageview", WebEvent.visitor_id.in_(singles),
                    WebEvent.timezone.isnot(None), WebEvent.timezone != "",
                    WebEvent.referrer.is_(None) | (WebEvent.referrer == ""),
                    WebEvent.utm_source.is_(None) | (WebEvent.utm_source == ""),
                    not_(func.coalesce(WebEvent.user_agent, "").ilike("%headless%")))
            .all())
    groups: dict = {}
    for vid, at, tz, path in rows:
        groups.setdefault((at.replace(minute=0, second=0, microsecond=0), tz), []).append((vid, path))
    bursts = []
    for (hour, tz), items in sorted(groups.items()):
        pages = len({p for _, p in items})
        if len(items) >= ROBOT_BURST_MIN_VISITORS and pages >= ROBOT_BURST_MIN_PAGE_SHARE * len(items):
            bursts.append({"hour": hour, "timezone": tz, "visitors": len(items), "pages": pages,
                           "visitor_ids": [v for v, _ in items]})
    db.info["robot_bursts"] = bursts
    return bursts


def _robot_summary(db: Session, cutoff: datetime) -> dict:
    """Сборщик под видом людей за период: всего и по наплывам (каждый такой «посетитель» — один просмотр)."""
    bursts = [b for b in _disguised_robot_bursts(db) if b["hour"] >= cutoff.replace(minute=0, second=0, microsecond=0)]
    return {"pageviews": sum(b["visitors"] for b in bursts), "bursts": [
        {"hour": b["hour"].isoformat(), "timezone": b["timezone"], "visitors": b["visitors"], "pages": b["pages"]}
        for b in bursts],
        "rule": f"≥ {ROBOT_BURST_MIN_VISITORS} посетителей с одним просмотром за час в одном часовом поясе, без перехода, "
                f"≥ {int(ROBOT_BURST_MIN_PAGE_SHARE * 100)}% — разные страницы"}


def _counted_pageview(db: Session | None = None):
    """Условие «просмотр живого посетителя»: pageview и не наша проверка (браузер без окна; ноутбук в окне выше);
    с db — и не сборщик под видом людей (_disguised_robot_bursts). Без visitor_id запись остаётся посетителем."""
    own_check = or_(
        func.coalesce(WebEvent.user_agent, "").ilike("%headless%"),
        and_(WebEvent.country.is_(None),
             WebEvent.created_at >= OWN_CHECK_NO_COUNTRY_FROM,
             WebEvent.created_at < OWN_CHECK_NO_COUNTRY_TO),
    )
    cond = and_(WebEvent.event_type == "pageview", not_(own_check))
    robots = [v for b in (_disguised_robot_bursts(db) if db is not None else []) for v in b["visitor_ids"]]
    if robots:
        cond = and_(cond, or_(WebEvent.visitor_id.is_(None), not_(WebEvent.visitor_id.in_(robots))))
    return cond


def _marketing_only(query):
    normalized_path = func.lower(WebEvent.path)
    excluded_path = or_(*[
        or_(normalized_path == prefix, normalized_path.like(prefix + "/%"))
        for prefix in MARKETING_EXCLUDED_PREFIXES
    ])
    return query.filter(WebEvent.path.isnot(None), not_(excluded_path))


@app.get("/api/monitoring/analytics")
async def get_analytics(days: int = 30, db: Session = Depends(get_db)):
    """Агрегаты посещаемости сайта за период + воронка по существующим данным."""
    days = max(1, min(days, 365))
    cutoff = datetime.utcnow() - timedelta(days=days)
    base = db.query(WebEvent).filter(
        WebEvent.created_at >= cutoff,
        _counted_pageview(db),
    )
    marketing_base = _marketing_only(base)

    pageviews = base.count()
    unique_visitors = (
        db.query(func.count(func.distinct(WebEvent.visitor_id)))
        .filter(WebEvent.created_at >= cutoff, _counted_pageview(db))
        .scalar()
    ) or 0
    sessions = (
        db.query(func.count(func.distinct(WebEvent.session_id)))
        .filter(WebEvent.created_at >= cutoff, _counted_pageview(db))
        .scalar()
    ) or 0

    def _top(column, limit=10, query=base):
        rows = (
            query.with_entities(column, func.count(WebEvent.id).label("c"))
            .filter(column.isnot(None))
            .group_by(column)
            .order_by(func.count(WebEvent.id).desc())
            .limit(limit)
            .all()
        )
        return [{"key": r[0], "count": int(r[1])} for r in rows]

    def _top_safe_url(query, column, limit=10, path_only=False):
        rows = (
            query.with_entities(column, func.count(WebEvent.id).label("c"))
            .filter(column.isnot(None))
            .group_by(column)
            .order_by(func.count(WebEvent.id).desc())
            .all()
        )
        counts = {}
        for raw_value, count in rows:
            safe_value = sanitize_analytics_path(raw_value) if path_only else sanitize_analytics_url(raw_value)
            if safe_value:
                counts[safe_value] = counts.get(safe_value, 0) + int(count)
        return [
            {"key": key, "count": count}
            for key, count in sorted(counts.items(), key=lambda item: item[1], reverse=True)[:limit]
        ]

    def _totals(query):
        return {
            "pageviews": int(query.count()),
            "unique_visitors": int(query.with_entities(func.count(func.distinct(WebEvent.visitor_id))).scalar() or 0),
            "sessions": int(query.with_entities(func.count(func.distinct(WebEvent.session_id))).scalar() or 0),
        }

    marketing_ts_rows = (
        marketing_base.with_entities(
            func.date(WebEvent.created_at).label("d"),
            func.count(WebEvent.id).label("views"),
            func.count(func.distinct(WebEvent.visitor_id)).label("visitors"),
        )
        .group_by(func.date(WebEvent.created_at))
        .order_by(func.date(WebEvent.created_at))
        .all()
    )

    # Таймсерия по дням (через date())
    ts_rows = (
        db.query(
            func.date(WebEvent.created_at).label("d"),
            func.count(WebEvent.id).label("views"),
            func.count(func.distinct(WebEvent.visitor_id)).label("visitors"),
        )
        .filter(WebEvent.created_at >= cutoff, _counted_pageview(db))
        .group_by(func.date(WebEvent.created_at))
        .order_by(func.date(WebEvent.created_at))
        .all()
    )
    timeseries = [
        {"date": str(r[0]), "views": int(r[1]), "visitors": int(r[2])} for r in ts_rows
    ]

    # Переходы из нейросетей (utm_source=chatgpt.com, Referer perplexity.ai …) — это GEO:
    # показываются во вкладке GEO (/visibility/ai-referrals), из SEO-списков исключаются.
    attributed = (
        db.query(WebEvent.utm_source, WebEvent.referrer)
        .filter(
            WebEvent.created_at >= cutoff,
            _counted_pageview(db),
            (WebEvent.utm_source.isnot(None)) | (WebEvent.referrer.isnot(None)),
        )
        .all()
    )
    ai_pageviews = sum(1 for u, r in attributed if classify_ai_source(u, r))

    def _top_non_ai(column, is_utm: bool, limit=10):
        rows = _top(column, limit=limit + 30, query=base)
        keep = [
            r for r in rows
            if not (classify_ai_source(r["key"], None) if is_utm else classify_ai_source(None, r["key"]))
        ]
        return keep[:limit]

    sources = _top_non_ai(WebEvent.utm_source, is_utm=True)

    # [03.12 · владелец: «предложения по публикациям в LinkedIn», метки на каждый пост] Визиты по паре
    # источник + кампания (utm_campaign = номер поста): top_sources видит только «linkedin» целиком.
    campaign_rows = (
        base.with_entities(
            WebEvent.utm_source, WebEvent.utm_campaign,
            func.count(WebEvent.id), func.count(func.distinct(WebEvent.visitor_id)),
            func.count(func.distinct(WebEvent.session_id)),
            func.min(WebEvent.created_at), func.max(WebEvent.created_at),
        )
        .filter(WebEvent.utm_campaign.isnot(None))
        .group_by(WebEvent.utm_source, WebEvent.utm_campaign)
        .order_by(func.count(WebEvent.id).desc())
        .limit(50)
        .all()
    )
    campaign_pages = {}
    for src, camp, raw_path, n in (
        base.with_entities(WebEvent.utm_source, WebEvent.utm_campaign, WebEvent.path, func.count(WebEvent.id))
        .filter(WebEvent.utm_campaign.isnot(None))
        .group_by(WebEvent.utm_source, WebEvent.utm_campaign, WebEvent.path)
        .all()
    ):
        safe = sanitize_analytics_path(raw_path)
        if safe:
            pages = campaign_pages.setdefault((src, camp), {})
            pages[safe] = pages.get(safe, 0) + int(n)
    campaigns = [
        {
            "source": src, "campaign": camp, "pageviews": int(views), "visitors": int(visitors),
            "sessions": int(sess), "first_seen": first.isoformat() if first else None,
            "last_seen": last.isoformat() if last else None,
            "pages": [{"path": p, "views": v} for p, v in
                      sorted(campaign_pages.get((src, camp), {}).items(), key=lambda kv: kv[1], reverse=True)[:5]],
        }
        for src, camp, views, visitors, sess, first, last in campaign_rows
        if not classify_ai_source(src, None)
    ]

    # Воронка: визиты → запущенные ресёрчи → оценки (по тем же датам)
    researches = (
        db.query(func.count(ResearchReport.id))
        .filter(ResearchReport.created_at >= cutoff)
        .scalar()
    ) or 0
    ratings = (
        db.query(func.count(UserRating.id))
        .filter(UserRating.created_at >= cutoff)
        .scalar()
    ) or 0

    return {
        "period_days": days,
        "totals": {
            "pageviews": pageviews,
            "unique_visitors": int(unique_visitors),
            "sessions": int(sessions),
        },
        "timeseries": timeseries,
        "top_pages": _top_safe_url(base, WebEvent.path, path_only=True),
        "top_sources": sources,
        "campaigns": campaigns,
        "top_referrers": [
            item for item in _top_safe_url(base, WebEvent.referrer)
            if not classify_ai_source(None, item["key"])
        ],
        "marketing": {
            "totals": _totals(marketing_base),
            "timeseries": [
                {"date": str(r[0]), "views": int(r[1]), "visitors": int(r[2])}
                for r in marketing_ts_rows
            ],
            "top_pages": _top_safe_url(marketing_base, WebEvent.path, path_only=True),
            "excluded_route_groups": ["account", "auth", "monitoring", "api", "beta", "fin-model", "MRS workbench"],
        },
        "ai_referral_pageviews": ai_pageviews,
        # [26.12 · владелец «роботов надо учитывать отдельно»] не в totals/timeseries выше — отдельным числом
        "disguised_robots": _robot_summary(db, cutoff),
        "devices": _top(WebEvent.device_type, 5, query=base),
        "browsers": _top(WebEvent.browser, 6, query=base),
        "countries": _top(WebEvent.country, 10, query=base),
        "funnel": {
            "visitors": int(unique_visitors),
            "sessions": int(sessions),
            "researches": int(researches),
            "ratings": int(ratings),
        },
    }


@app.get("/api/monitoring/analytics/pages")
async def get_analytics_pages(days: int = 30, scope: str = "marketing", section: str = "",
                              db: Session = Depends(get_db)):
    """[01.12 · INFO.md п.21] Все страницы за период, без обрезки до 10: просмотры, уникальные посетители, последний просмотр.
    scope=marketing — публичные страницы (как marketing.top_pages), all — все. section=blog — только /blog/… и /ru/blog/….
    page — путь без «/ru», чтобы сложить EN и RU одной статьи."""
    days = max(1, min(days, 365))
    if scope not in ("marketing", "all"):
        raise HTTPException(status_code=400, detail="scope: marketing | all")
    section = section.strip("/").lower()
    cutoff = datetime.utcnow() - timedelta(days=days)
    base = db.query(WebEvent).filter(WebEvent.created_at >= cutoff, _counted_pageview(db))
    if scope == "marketing":
        base = _marketing_only(base)
    rows = base.with_entities(WebEvent.path, WebEvent.visitor_id, WebEvent.created_at).filter(WebEvent.path.isnot(None)).all()

    pages = {}
    for raw_path, visitor_id, created_at in rows:
        path = sanitize_analytics_path(raw_path)
        if not path:
            continue
        lang = "ru" if path == "/ru" or path.startswith("/ru/") else "en"
        page = (path[3:] or "/") if lang == "ru" else path
        if section and not (page.lower() == "/" + section or page.lower().startswith("/" + section + "/")):
            continue
        p = pages.setdefault(path, {"path": path, "page": page, "lang": lang, "views": 0, "visitors": set(), "last_view": None})
        p["views"] += 1
        if visitor_id:
            p["visitors"].add(visitor_id)
        if created_at and (p["last_view"] is None or created_at > p["last_view"]):
            p["last_view"] = created_at

    items = [
        {**p, "visitors": len(p["visitors"]), "last_view": p["last_view"].isoformat() if p["last_view"] else None}
        for p in pages.values()
    ]
    items.sort(key=lambda p: (-p["views"], p["path"]))
    return {
        "period_days": days,
        "scope": scope,
        "section": section or None,
        "pages_count": len(items),
        "pageviews": sum(p["views"] for p in items),
        "pages": items,
    }


@app.get("/api/monitoring/user-stats")
async def get_user_stats():
    """
    Прокси к user-service /api/stats/public (агрегаты регистраций).
    Токен хранится на сервере мониторинга и не попадает в браузер.
    """
    import httpx
    base = (config.USER_SERVICE_URL or "").rstrip("/")
    token = config.USER_SERVICE_STATS_TOKEN
    if not base or not token:
        return {"configured": False}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{base}/api/stats/public",
                headers={"X-Stats-Token": token},
            )
        if resp.status_code != 200:
            return {"configured": True, "error": f"HTTP {resp.status_code}"}
        return {"configured": True, "stats": resp.json()}
    except Exception as e:
        logger.error(f"Error fetching user-service stats: {e}")
        return {"configured": True, "error": str(e)}


async def _proxy_admin_user_service(
    request: Request,
    method: str,
    path: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
):
    base = (config.USER_SERVICE_URL or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="user-service is not configured")
    authorization = request.headers.get("authorization")
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing admin token")

    import httpx
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.request(
                method,
                f"{base}{path}",
                params=params,
                json=json_body,
                headers={"Authorization": authorization},
            )
        try:
            payload = response.json()
        except ValueError:
            payload = {"detail": "Invalid response from user-service"}
        if response.status_code >= 400:
            return JSONResponse(status_code=response.status_code, content=payload)
        return payload
    except httpx.RequestError as e:
        logger.error("User-service admin request failed: %s", e)
        raise HTTPException(status_code=502, detail="user-service request failed") from e


@app.get("/api/monitoring/users")
async def list_registered_users(
    request: Request,
    page: int = 0,
    size: int = 25,
    search: str = "",
):
    return await _proxy_admin_user_service(
        request,
        "GET",
        "/api/admin/users",
        params={"page": page, "size": size, "search": search},
    )


@app.put("/api/monitoring/users/{user_id}/status")
async def update_registered_user_status(
    user_id: int,
    payload: UserStatusUpdate,
    request: Request,
):
    return await _proxy_admin_user_service(
        request,
        "PUT",
        f"/api/admin/users/{user_id}/status",
        json_body=payload.model_dump(),
    )


def _send_beta_or_account_invite(email: str, invite_url: str, locale: str, role: str, beta: bool) -> str:
    """Send a one-time account/beta link (Resend; Brevo when Resend is not set or refuses). Returns the path taken —
    "resend" / "brevo" / "brevo-fallback" — or "" when nothing was sent."""
    if not email or not invite_url:
        return ""
    from monitoring.invite_email import build_invite_email
    from monitoring.link_mailer import send_link_email
    via = send_link_email(email, lambda direct: build_invite_email(invite_url, locale, beta, direct),
                          "beta-invite" if beta else "account-invite")
    if not via:
        logger.warning("Could not send account invite to %s", email)
    return via


@app.post("/api/monitoring/users")
async def create_or_assign_registered_user(request: Request, payload: dict):
    result = await _proxy_admin_user_service(request, "POST", "/api/admin/users", json_body=payload)
    if isinstance(result, JSONResponse):
        return result
    invite_url = result.get("inviteUrl") or ""
    user = result.get("user") or {}
    sent = _send_beta_or_account_invite(
        user.get("email") or payload.get("email") or "",
        invite_url,
        payload.get("locale", "en"),
        user.get("role") or payload.get("role", "USER"),
        (user.get("role") or payload.get("role", "USER")) == "BETA_TESTER",
    ) if invite_url else ""
    return {**result, "emailSent": bool(sent), "emailVia": sent}


@app.put("/api/monitoring/users/{user_id}/role")
async def update_registered_user_role(user_id: int, payload: dict, request: Request):
    return await _proxy_admin_user_service(
        request, "PUT", f"/api/admin/users/{user_id}/role", json_body=payload
    )


@app.post("/api/monitoring/beta-invites")
async def create_market_research_beta_invite(request: Request, payload: dict):
    result = await _proxy_admin_user_service(
        request, "POST", "/api/admin/users/beta-invites", json_body=payload
    )
    if isinstance(result, JSONResponse):
        return result
    sent = _send_beta_or_account_invite(
        result.get("email") or payload.get("email") or "",
        result.get("inviteUrl") or "",
        payload.get("locale", "en"),
        "BETA_TESTER",
        True,
    )
    return {**result, "emailSent": bool(sent), "emailVia": sent}


LOGIN_LINK_URL_PREFIX = "https://www.upgrowplan.com/"   # the site's sign-in pages; anything else is refused


@app.post("/api/internal/login-link-email")
async def send_login_link_email(request: Request, payload: dict):
    """[22.10 · tester locked out on his computer after the one-time invite was used on the phone] User service has no
    mail path on Heroku; it asks Monitoring to email a self-service sign-in link. Server-to-server: X-Internal-Token ==
    USER_SERVICE_MAIL_TOKEN (unset → 503, fail-closed); only links to our site are sent (not an open mail relay)."""
    import hmac
    expected = (get_config().USER_SERVICE_MAIL_TOKEN or "").strip()
    if not expected:
        return JSONResponse(status_code=503, content={"detail": "login-link mail is not configured"})
    given = request.headers.get("X-Internal-Token") or ""
    if not hmac.compare_digest(given, expected):
        return JSONResponse(status_code=403, content={"detail": "forbidden"})
    email = str(payload.get("email") or "").strip()
    url = str(payload.get("url") or "")
    if not email or "@" not in email or not url.startswith(LOGIN_LINK_URL_PREFIX):
        return JSONResponse(status_code=400, content={"detail": "email and a site link are required"})
    minutes = int(payload.get("minutes") or 30)
    from monitoring.invite_email import build_login_link_email
    from monitoring.link_mailer import send_link_email
    via = send_link_email(email, lambda direct: build_login_link_email(url, str(payload.get("locale") or "en"), minutes, direct),
                          "login-link")
    if not via:
        return JSONResponse(status_code=502, content={"detail": "email not sent"})
    return {"emailSent": True, "emailVia": via}


# ============================================================
# GEO Visibility — AI bot crawl tracking
# ============================================================

# Known AI crawler patterns: (display_name, ua_substring_lowercase)
_AI_BOT_PATTERNS = [
    ("GPTBot",            "gptbot"),
    ("OAI-SearchBot",     "oai-searchbot"),
    ("ChatGPT-User",      "chatgpt-user"),
    ("PerplexityBot",     "perplexitybot"),
    ("Perplexity-User",   "perplexity-user"),
    ("ClaudeBot",         "claudebot"),
    ("Claude-User",       "claude-user"),
    ("Claude-SearchBot",  "claude-searchbot"),
    ("anthropic-ai",      "anthropic-ai"),
    ("Google-Extended",   "google-extended"),
    ("CCBot",             "ccbot"),
    ("Applebot-Extended", "applebot-extended"),
    ("Meta-ExternalAgent","meta-externalagent"),
    ("Gemini",            "google-inspectiontool"),
]

def _detect_bot(ua: str) -> Optional[str]:
    """Возвращает имя AI-бота или None если UA не совпадает."""
    if not ua:
        return None
    u = ua.lower()
    for name, pattern in _AI_BOT_PATTERNS:
        if pattern in u:
            return name
    return None


@app.post("/api/monitoring/bot-crawl")
async def ingest_bot_crawl(payload: dict, db: Session = Depends(get_db)):
    """
    Fire-and-forget ingest: фронт (Next.js middleware) сообщает о визите AI-краулера.
    Требует X-Ingest-Token. Не блокирует ответ пользователю.

    Тело: { bot_name, bot_raw_ua?, url_path, crawled_at? }
    """
    bot_name = (payload.get("bot_name") or "").strip()
    url_path  = (payload.get("url_path") or "").strip()
    if not bot_name or not url_path:
        raise HTTPException(status_code=400, detail="bot_name and url_path are required")

    crawled_at = _parse_iso(payload.get("crawled_at")) or datetime.utcnow()

    try:
        db.add(BotCrawlEvent(
            bot_name=bot_name,
            bot_raw_ua=payload.get("bot_raw_ua"),
            url_path=url_path,
            crawled_at=crawled_at,
        ))
        db.commit()
        return {"ok": True}
    except Exception as e:
        db.rollback()
        logger.error(f"bot-crawl ingest error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Статьи блога с датами публикации (для расчёта time-to-first-crawl)
_BLOG_POSTS = {
    "/blog/opening-coffee-shop-milan-2026-competition":            "2026-07-22",
    "/blog/entrepreneur-rose-tinted-glasses-5-stress-test-metrics": "2026-06-15",
    "/blog/online-english-school-market-2026-competitor-analysis":  "2026-08-14",
    "/blog/ai-business-plan-generator-market-research-2026":        "2026-09-30",
}


@app.get("/api/monitoring/visibility/bot-crawls")
async def get_bot_crawls(
    days: int = 90,
    db: Session = Depends(get_db),
):
    """
    GEO Visibility — аналитика AI-краулеров:
    - recent_events: последние 100 событий
    - by_bot: сколько визитов от каждого бота
    - by_page: какие страницы, кто посещал, когда впервые
    - recommendations: что сделать чтобы улучшить охват
    """
    cutoff = datetime.utcnow() - timedelta(days=days)

    events = (
        db.query(BotCrawlEvent)
        .filter(BotCrawlEvent.crawled_at >= cutoff)
        .order_by(BotCrawlEvent.crawled_at.desc())
        .limit(200)
        .all()
    )

    # --- by_bot ---
    bot_counts: dict[str, int] = {}
    for e in events:
        bot_counts[e.bot_name] = bot_counts.get(e.bot_name, 0) + 1

    # --- by_page ---
    page_map: dict[str, dict] = {}
    for e in events:
        p = e.url_path
        if p not in page_map:
            page_map[p] = {"path": p, "bots": set(), "count": 0, "first_crawl": e.crawled_at, "last_crawl": e.crawled_at}
        page_map[p]["bots"].add(e.bot_name)
        page_map[p]["count"] += 1
        if e.crawled_at < page_map[p]["first_crawl"]:
            page_map[p]["first_crawl"] = e.crawled_at
        if e.crawled_at > page_map[p]["last_crawl"]:
            page_map[p]["last_crawl"] = e.crawled_at

    # Обогащаем страницы датой публикации и time_to_first_crawl_days
    for path, info in page_map.items():
        pub = _BLOG_POSTS.get(path)
        info["published_at"] = pub
        if pub:
            pub_dt = datetime.strptime(pub, "%Y-%m-%d")
            delta = (info["first_crawl"] - pub_dt).days
            info["days_to_first_crawl"] = max(0, delta)
        else:
            info["days_to_first_crawl"] = None
        info["bots"] = sorted(info["bots"])
        info["first_crawl"] = info["first_crawl"].isoformat()
        info["last_crawl"] = info["last_crawl"].isoformat()

    # --- recommendations ---
    recommendations = []
    crawled_paths = set(page_map.keys())
    for path, pub in _BLOG_POSTS.items():
        if path not in crawled_paths:
            pub_dt = datetime.strptime(pub, "%Y-%m-%d")
            age_days = (datetime.utcnow() - pub_dt).days
            recommendations.append({
                "type": "not_crawled",
                "severity": "info" if age_days < 7 else "warning" if age_days < 30 else "critical",
                "path": path,
                "published_at": pub,
                "age_days": age_days,
                "action": (
                    "New article — allow up to 7 days for AI-bot discovery; if it remains uncrawled, submit it via Bing IndexNow and add inbound links."
                    if age_days < 7
                    else "Submit to Bing IndexNow and share on LinkedIn to attract AI-bot discovery."
                ),
            })
        else:
            info = page_map[path]
            if info["days_to_first_crawl"] is not None and info["days_to_first_crawl"] > 14:
                recommendations.append({
                    "type": "slow_discovery",
                    "severity": "info",
                    "path": path,
                    "days_to_first_crawl": info["days_to_first_crawl"],
                    "action": "Discovery took over 2 weeks — add IndexNow or increase inbound links.",
                })
            known_bots = {"GPTBot", "OAI-SearchBot", "PerplexityBot", "ClaudeBot"}
            missing = known_bots - set(info["bots"])
            if missing:
                recommendations.append({
                    "type": "missing_bots",
                    "severity": "info",
                    "path": path,
                    "missing_bots": sorted(missing),
                    "action": f"Not yet crawled by {', '.join(sorted(missing))}. Check robots.txt allows these bots.",
                })

    if not bot_counts:
        recommendations.insert(0, {
            "type": "no_data",
            "severity": "warning",
            "action": "No AI bot crawl events yet. Deploy the middleware bot-detection to start collecting data.",
        })

    return {
        "period_days": days,
        "total_events": len(events),
        "by_bot": bot_counts,
        "by_page": list(page_map.values()),
        "recommendations": recommendations,
        "recent_events": [
            {
                "bot_name": e.bot_name,
                "url_path": e.url_path,
                "crawled_at": e.crawled_at.isoformat(),
            }
            for e in events[:100]
        ],
    }


@app.get("/api/monitoring/visibility/ai-referrals")
async def get_ai_referrals(days: int = 30, db: Session = Depends(get_db)):
    """
    GEO: визиты людей, пришедших по ссылке из ответа нейросети
    (utm_source=chatgpt.com / Referer perplexity.ai, claude.ai, gemini…).
    Для каждого визита: источник, страница входа, путь по сайту, длительность,
    устройство, язык/часовой пояс. Текст запроса нейросети не передают.
    """
    days = max(1, min(days, 365))
    cutoff = datetime.utcnow() - timedelta(days=days)
    cols = (
        WebEvent.created_at, WebEvent.path, WebEvent.referrer, WebEvent.utm_source,
        WebEvent.utm_medium, WebEvent.utm_campaign, WebEvent.session_id, WebEvent.visitor_id,
        WebEvent.device_type, WebEvent.browser, WebEvent.os, WebEvent.locale,
        WebEvent.timezone, WebEvent.country, WebEvent.locale_url,
    )
    rows = (
        db.query(*cols)
        .filter(WebEvent.created_at >= cutoff, _counted_pageview(db))
        .order_by(WebEvent.created_at.asc())
        .limit(50000)
        .all()
    )
    events = [{c.key: v for c, v in zip(cols, r)} for r in rows]
    result = build_ai_referrals(events)
    result["period_days"] = days
    result["events_scanned"] = len(events)
    result["events_cap_reached"] = len(events) >= 50000
    return result


# ── [20.11 · владелец «в мониторинге, отдельный пункт меню — сводка и состояние провайдеров»] ─────────────────────────

@app.get("/api/monitoring/providers")
async def providers_state(refresh: bool = False, db: Session = Depends(get_db)):
    """Состояние поставщиков данных: справочник + последний замер. Замер старше PROVIDERS_STALE_HOURS (сервис спит на Eco)
    или refresh=1 — сначала новый замер (бесплатные запросы остатка, ≈5–10 с). Читают меню мониторинга, агент-сводка, позже MRS."""
    from monitoring import providers as P
    from monitoring.tasks import latest_provider_checks, providers_stale, providers_check_task, PROVIDERS_STALE_HOURS
    latest = latest_provider_checks(db)
    refreshed = None
    if refresh or providers_stale(latest):
        refreshed = await asyncio.get_running_loop().run_in_executor(None, providers_check_task)
        db.expire_all()
        latest = latest_provider_checks(db)
    rows = P.view(latest)
    checked = [r["checked_at"] for r in rows if r["checked_at"]]
    return {"checked_at": max(checked) if checked else None, "stale_hours": PROVIDERS_STALE_HOURS,
            "refreshed_now": refreshed is not None, "refresh_result": refreshed, "low_runs": P.catalog().get("low_runs"),
            "providers": rows}


# ── [01.12.2026 · владелец «1 A / 2 ок / 3 Healthchecks.io»] параметры сервера Hetzner во вкладке «Здоровье системы» ─────────

@app.post("/api/monitoring/server-metrics")
async def server_metrics_ingest(request: Request, db: Session = Depends(get_db)):
    """Снимок от скрипта на сервере (X-Ingest-Token). Сохраняет, проверяет пороги (monitoring/server_metrics.py), шлёт тревогу при
    смене состояния проверки — так же, как проверки сервисов (AlertManager)."""
    from monitoring import server_metrics as SM
    from monitoring.models import ServerMetric, ServerCheckState, SystemAlert
    from monitoring.alerting import AlertManager
    try:
        p = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body is not JSON")
    errs = SM.validate(p)
    if errs:
        raise HTTPException(status_code=422, detail=errs)
    try:
        collected = datetime.fromisoformat(str(p["collected_at"]).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        raise HTTPException(status_code=422, detail=["collected_at — не дата ISO"])
    prev = db.query(ServerMetric).filter(ServerMetric.host == p["host"]).order_by(desc(ServerMetric.collected_at)).first()
    checks = SM.evaluate(p, prev.payload if prev else None)
    row = ServerMetric(host=p["host"], collected_at=collected, payload=p, checks=checks, overall=SM.overall(checks))
    db.add(row)

    am, now, to_send = AlertManager(), datetime.utcnow(), []
    states = {s.name: s for s in db.query(ServerCheckState).filter(ServerCheckState.name.in_(list(checks))).all()}
    for name, c in checks.items():
        st = states.get(name)
        prev_status = st.status if st else None
        if am.should_send_alert(name, c["status"], prev_status):
            msg = f"{name}: снова в порядке ({c['message']})" if c["status"] == SM.HEALTHY else f"{name}: {c['message']}"
            alert = SystemAlert(severity=am.get_alert_severity(c["status"]), service_name=name, message=msg, created_at=now)
            db.add(alert)
            to_send.append(alert)
        if st is None:
            db.add(ServerCheckState(name=name, status=c["status"], message=c["message"], changed_at=now, updated_at=now))
        else:
            if st.status != c["status"]:
                st.changed_at = now
            st.status, st.message, st.updated_at = c["status"], c["message"], now
    db.commit()
    for alert in to_send:
        try:
            await am.send_alert(alert)
        except Exception as e:
            logger.error(f"[SERVER-METRICS] alert send failed: {e}")
    return {"stored": row.id, "overall": row.overall, "alerts": len(to_send),
            "checks": {k: v["status"] for k, v in checks.items()}}


@app.get("/api/monitoring/server-metrics/latest")
async def server_metrics_latest(host: Optional[str] = None, db: Session = Depends(get_db)):
    """Последний снимок + проверки + возраст (stale — дольше 15 мин нет данных: скрипт или сервер не работают)."""
    from monitoring import server_metrics as SM
    from monitoring.models import ServerMetric
    q = db.query(ServerMetric)
    if host:
        q = q.filter(ServerMetric.host == host)
    row = q.order_by(desc(ServerMetric.collected_at)).first()
    if not row:
        return {"available": False}
    age = (datetime.utcnow() - row.collected_at).total_seconds()
    return {"available": True, "host": row.host, "collected_at": row.collected_at.isoformat() + "Z", "age_seconds": int(age),
            "stale": age > SM.STALE_SECONDS, "overall": row.overall, "checks": row.checks, "payload": row.payload}


@app.get("/api/monitoring/server-metrics/history")
async def server_metrics_history(hours: int = 24, host: Optional[str] = None, db: Session = Depends(get_db)):
    """Сжатые точки для графиков (по умолчанию 24 ч, не больше 14 суток)."""
    from monitoring import server_metrics as SM
    from monitoring.models import ServerMetric
    hours = max(1, min(int(hours), 14 * 24))
    q = db.query(ServerMetric.collected_at, ServerMetric.payload).filter(
        ServerMetric.collected_at >= datetime.utcnow() - timedelta(hours=hours))
    if host:
        q = q.filter(ServerMetric.host == host)
    rows = q.order_by(ServerMetric.collected_at).all()
    return {"hours": hours, "points": [SM.history_point(t.isoformat() + "Z", p) for t, p in rows]}


class KnowledgeIn(BaseModel):
    entries: List[dict]


@app.post("/api/monitoring/knowledge")
async def knowledge_add(body: KnowledgeIn, db: Session = Depends(get_db)):
    """Записи базы знаний (X-Ingest-Token). Повтор «субъект + факт» и похожее на секрет — не записываются."""
    from monitoring.knowledge import validate
    from monitoring.models import KnowledgeEntry
    added, skipped = [], []
    seen = {k for (k,) in db.query(KnowledgeEntry.key).all()}
    for e in body.entries[:200]:
        clean, why = validate(e)
        if not clean:
            skipped.append({"subject": e.get("subject"), "reason": why})
            continue
        if clean["key"] in seen:
            skipped.append({"subject": clean["subject"], "reason": "уже есть"})
            continue
        db.add(KnowledgeEntry(**clean))
        seen.add(clean["key"])
        added.append(clean["subject"])
    db.commit()
    return {"added": len(added), "skipped": skipped}


@app.get("/api/monitoring/knowledge")
async def knowledge_list(section: Optional[str] = None, q: Optional[str] = None, limit: int = 500,
                         db: Session = Depends(get_db)):
    from monitoring.knowledge import SECTIONS
    from monitoring.models import KnowledgeEntry
    query = db.query(KnowledgeEntry)
    if section:
        query = query.filter(KnowledgeEntry.section == section)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(KnowledgeEntry.subject.ilike(like), KnowledgeEntry.fact.ilike(like)))
    rows = query.order_by(KnowledgeEntry.event_date.desc(), KnowledgeEntry.id.desc()).limit(min(limit, 2000)).all()
    return {"sections": SECTIONS, "total": len(rows), "entries": [
        {"id": r.id, "section": r.section, "subject": r.subject, "fact": r.fact, "source": r.source,
         "date": r.event_date, "author": r.author, "created_at": r.created_at.isoformat()} for r in rows]}


@app.get("/api/monitoring/knowledge.md")
async def knowledge_markdown(db: Session = Depends(get_db)):
    """[20.11 · владелец «адрес базы знаний для целей разработки»] Вся база знаний одним Markdown-текстом по разделам —
    для сессий разработки, WebFetch, MRS. Доступ: пароль на чтение (заголовок X-Read-Token или ?key= в ссылке)."""
    from fastapi.responses import PlainTextResponse
    from monitoring.knowledge import SECTIONS
    from monitoring.models import KnowledgeEntry
    rows = db.query(KnowledgeEntry).order_by(KnowledgeEntry.event_date.asc(), KnowledgeEntry.id.asc()).all()
    lines = ["# База знаний Upgrowplan", "",
             f"Записей: {len(rows)} · выгружено {datetime.utcnow():%Y-%m-%d %H:%M} UTC · ведёт founder-agent и владелец; "
             "повторы и секреты отсекает сервер.", ""]
    for key, title in SECTIONS.items():
        part = [r for r in rows if r.section == key]
        lines += [f"## {title}", ""]
        lines += [f"- {r.event_date or r.created_at.strftime('%Y-%m-%d')} · **{r.subject}** — {r.fact}"
                  + (f" _(источник: {r.source})_" if r.source else "") for r in part] or ["_пока пусто_"]
        lines.append("")
    return PlainTextResponse("\n".join(lines), media_type="text/markdown; charset=utf-8")


class DigestIn(BaseModel):
    day: str
    text: str
    meta: Optional[dict] = None


@app.post("/api/monitoring/digests")
async def digest_save(body: DigestIn, db: Session = Depends(get_db)):
    """Утренняя сводка founder-agent (X-Ingest-Token); повтор за тот же день — замена."""
    from monitoring.models import OwnerDigest
    row = db.query(OwnerDigest).filter(OwnerDigest.day == body.day[:10]).first()
    if row:
        row.text, row.meta, row.created_at = body.text, body.meta, datetime.utcnow()
    else:
        db.add(OwnerDigest(day=body.day[:10], text=body.text, meta=body.meta))
    db.commit()
    return {"ok": True, "day": body.day[:10]}


@app.get("/api/monitoring/digests")
async def digest_list(limit: int = 14, db: Session = Depends(get_db)):
    from monitoring.models import OwnerDigest
    rows = db.query(OwnerDigest).order_by(OwnerDigest.day.desc()).limit(min(limit, 90)).all()
    return {"digests": [{"day": r.day, "text": r.text, "meta": r.meta, "created_at": r.created_at.isoformat()} for r in rows]}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
