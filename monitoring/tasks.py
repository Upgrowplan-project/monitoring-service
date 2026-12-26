from celery import Celery
from celery.schedules import crontab
from datetime import datetime
import logging
import os
from .config import get_config
from .database import get_db_session
from .models import ServiceHealth, SystemAlert, UserActivity, GeoCheck
from .health_checkers import check_all_services
from .alerting import AlertManager

logger = logging.getLogger(__name__)

# Инициализация Celery
config = get_config()
celery_app = Celery(
    'monitoring',
    broker=config.REDIS_URL,
    backend=config.REDIS_URL
)

# Конфигурация Celery
celery_app.conf.update(
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='UTC',
    enable_utc=True,
)


HEALTH_CHECK_INTERVAL_SECONDS = float(os.getenv("HEALTH_CHECK_INTERVAL_SECONDS", "300"))
HEALTH_DUE_SLACK_SECONDS = 60.0  # see health_check_due


def health_check_due(last_checked, now=None, interval: float = None) -> bool:
    """[28.11 · владелец «2 да»] Чистая функция (гейт): пора ли проверять сервисы. Раньше проверка шла через 5 с после
    КАЖДОГО старта мониторинга (интервал 86400 считался от старта, а Eco стартует много раз в сутки) — и будила соседей.
    Теперь — по журналу ServiceHealth: последняя проверка старше интервала (или её нет)."""
    # [26.12.2026 · владелец «перенеси проверку сайта на мониторинг»] Допуск: планировщик будит раз в `interval` от НАЧАЛА
    # прошлой проверки, а журнал хранит время записи результата (на 1–2 с позже) → при пробуждении прошло чуть меньше
    # интервала, проверка пропускалась и шла раз в 2 интервала (замер 25–26.12 при 900 с: 22 проверки за 10.5 ч ≈ раз в
    # 30 мин). Проверка считается пора, если до срока меньше HEALTH_DUE_SLACK_SECONDS (но не больше 10% интервала).
    now = now or datetime.utcnow()
    interval = HEALTH_CHECK_INTERVAL_SECONDS if interval is None else interval
    slack = min(HEALTH_DUE_SLACK_SECONDS, interval * 0.1)
    return last_checked is None or (now - last_checked).total_seconds() >= interval - slack


@celery_app.task(name='monitoring.check_all_services')
def check_all_services_task(force: bool = False):
    """
    Периодическая проверка всех сервисов — не чаще HEALTH_CHECK_INTERVAL_SECONDS по журналу (см. health_check_due);
    force=True — вне расписания.
    """
    import asyncio

    try:
        if not force:
            with get_db_session() as db:
                last = db.query(ServiceHealth).filter(ServiceHealth.service_type == "service") \
                    .order_by(ServiceHealth.last_checked.desc()).first()
                last_checked = last.last_checked if last else None
            if not health_check_due(last_checked):
                return {"status": "skipped", "reason": "checked recently", "last_checked": str(last_checked)}
        logger.info("Starting service health checks...")
        
        # Запускаем async функцию
        results = asyncio.run(check_all_services(config))
        
        alert_manager = AlertManager()
        
        # Сохраняем результаты в БД
        with get_db_session() as db:
            for result in results:
                service_name = result["service_name"]
                
                # Получаем предыдущий статус
                previous = db.query(ServiceHealth).filter(
                    ServiceHealth.service_name == service_name
                ).order_by(ServiceHealth.last_checked.desc()).first()
                
                previous_status = previous.status if previous else None
                current_status = result["status"]
                
                # Создаем запись в БД
                health_record = ServiceHealth(
                    service_name=service_name,
                    service_type=result["service_type"],
                    status=current_status,
                    response_time=result.get("response_time"),
                    error_message=result.get("error_message"),
                    # Сохраняем дополнительные данные в поле additional_info
                    additional_info=result.get("metadata") or result.get("additional_info"),
                    last_checked=datetime.utcnow()
                )
                db.add(health_record)
                
                # Проверяем, нужно ли создать алерт
                if alert_manager.should_send_alert(service_name, current_status, previous_status):
                    severity = alert_manager.get_alert_severity(current_status)
                    
                    # Формируем сообщение
                    if current_status == "healthy" and previous_status in ["degraded", "down"]:
                        message = f"Service recovered: {service_name} is now healthy"
                    elif current_status == "down":
                        error_msg = result.get("error_message", "Unknown error")
                        message = f"Service is down: {error_msg}"
                    else:  # degraded
                        error_msg = result.get("error_message", "Performance issues detected")
                        message = f"Service degraded: {error_msg}"
                    
                    alert = SystemAlert(
                        severity=severity,
                        service_name=service_name,
                        message=message,
                        created_at=datetime.utcnow()
                    )
                    db.add(alert)
                    db.commit()
                    
                    # Отправляем уведомление
                    asyncio.run(alert_manager.send_alert(alert))
            
            db.commit()
        
        logger.info(f"Health checks completed: {len(results)} services checked")
        return {"status": "success", "services_checked": len(results)}
    
    except Exception as e:
        logger.error(f"Error in check_all_services_task: {e}")
        return {"status": "error", "message": str(e)}


@celery_app.task(name='monitoring.check_redis_memory')
def check_redis_memory_task():
    """
    Проверка памяти Redis каждые 2 минуты.
    Автоматически очищает research:* ключи если превышен cleanup_threshold.
    """
    import asyncio
    from .health_checkers import HealthChecker

    cfg = get_config()
    redis_url = getattr(cfg, "MARKET_RESEARCH_REDIS_URL", None)

    if not redis_url:
        return {"status": "skipped", "reason": "MARKET_RESEARCH_REDIS_URL not configured"}

    try:
        result = asyncio.run(HealthChecker.check_redis_memory(
            redis_url,
            plan_limit_mb=getattr(cfg, "REDIS_PLAN_LIMIT_MB", 27.0),
            warning_threshold=getattr(cfg, "REDIS_MEMORY_WARNING_THRESHOLD", 70.0),
            cleanup_threshold=getattr(cfg, "REDIS_MEMORY_CLEANUP_THRESHOLD", 80.0),
        ))

        alert_manager = AlertManager()
        meta = result.get("metadata", {})

        with get_db_session() as db:
            previous = db.query(ServiceHealth).filter(
                ServiceHealth.service_name == "Redis: Market Research"
            ).order_by(ServiceHealth.last_checked.desc()).first()
            previous_status = previous.status if previous else None
            current_status = result["status"]

            health_record = ServiceHealth(
                service_name="Redis: Market Research",
                service_type="redis",
                status=current_status,
                response_time=result.get("response_time"),
                error_message=result.get("error_message"),
                additional_info=meta,
                last_checked=datetime.utcnow()
            )
            db.add(health_record)

            if alert_manager.should_send_alert("Redis: Market Research", current_status, previous_status):
                severity = alert_manager.get_alert_severity(current_status)
                if current_status == "healthy" and previous_status in ["degraded", "down"]:
                    message = f"Redis memory recovered: {meta.get('used_percent', '?')}% used"
                elif meta.get("cleanup_triggered"):
                    message = (
                        f"Redis auto-cleanup triggered at {meta.get('used_percent', '?')}% "
                        f"({meta.get('used_mb', '?')}MB/{meta.get('plan_limit_mb', '?')}MB) "
                        f"— deleted {meta.get('keys_deleted', 0)} keys"
                    )
                else:
                    message = (
                        f"Redis memory {current_status}: "
                        f"{meta.get('used_percent', '?')}% used "
                        f"({meta.get('used_mb', '?')}MB/{meta.get('plan_limit_mb', '?')}MB)"
                    )

                alert = SystemAlert(
                    severity=severity,
                    service_name="Redis: Market Research",
                    message=message,
                    created_at=datetime.utcnow()
                )
                db.add(alert)
                db.commit()
                asyncio.run(alert_manager.send_alert(alert))

            db.commit()

        logger.info(
            f"[Redis Check] {current_status} — "
            f"{meta.get('used_percent', '?')}% "
            f"({meta.get('used_mb', '?')}MB/{meta.get('plan_limit_mb', '?')}MB)"
            + (f", cleaned {meta.get('keys_deleted')} keys" if meta.get("cleanup_triggered") else "")
        )
        return result

    except Exception as e:
        logger.error(f"Error in check_redis_memory_task: {e}")
        return {"status": "error", "message": str(e)}


@celery_app.task(name='monitoring.collect_user_activity')
def collect_user_activity_task():
    """
    Сбор метрик активности пользователей
    Запускается каждую минуту
    """
    try:
        logger.info("Collecting user activity metrics...")
        
        # Здесь нужно будет подключить твою аналитику
        # Например, запрос к твоему API для получения текущих метрик
        
        # Заглушка для примера
        activity_data = {
            "active_users": 0,  # Получить из твоей аналитики
            "total_requests": 0,  # Получить из твоей аналитики
            "avg_response_time": 0.0  # Получить из твоей аналитики
        }
        
        # Сохраняем в БД
        with get_db_session() as db:
            activity = UserActivity(
                timestamp=datetime.utcnow(),
                active_users=activity_data["active_users"],
                total_requests=activity_data["total_requests"],
                avg_response_time=activity_data["avg_response_time"]
            )
            db.add(activity)
            db.commit()
        
        logger.info("User activity metrics collected")
        return {"status": "success"}
    
    except Exception as e:
        logger.error(f"Error in collect_user_activity_task: {e}")
        return {"status": "error", "message": str(e)}


@celery_app.task(name='monitoring.cleanup_old_data')
def cleanup_old_data_task():
    """
    Очистка старых данных из БД
    Запускается раз в день
    """
    try:
        from datetime import timedelta
        
        logger.info("Cleaning up old data...")
        
        with get_db_session() as db:
            # Удаляем метрики старше 30 дней
            cutoff_date = datetime.utcnow() - timedelta(days=30)
            
            deleted_health = db.query(ServiceHealth).filter(
                ServiceHealth.last_checked < cutoff_date
            ).delete()
            
            deleted_activity = db.query(UserActivity).filter(
                UserActivity.timestamp < cutoff_date
            ).delete()
            
            # [01.12.2026] снимки сервера — 14 дней (≈ 4 000 точек при шаге 5 мин)
            from .models import ServerMetric
            deleted_server = db.query(ServerMetric).filter(
                ServerMetric.collected_at < datetime.utcnow() - timedelta(days=14)
            ).delete()
            if deleted_server:
                logger.info(f"Cleanup: {deleted_server} server metric snapshots older than 14 days deleted")

            # Удаляем resolved алерты старше 7 дней
            alert_cutoff = datetime.utcnow() - timedelta(days=7)
            deleted_alerts = db.query(SystemAlert).filter(
                SystemAlert.resolved == True,
                SystemAlert.resolved_at < alert_cutoff
            ).delete()
            
            db.commit()
        
        logger.info(f"Cleanup completed: {deleted_health} health records, "
                   f"{deleted_activity} activity records, "
                   f"{deleted_alerts} alerts deleted")
        
        return {
            "status": "success",
            "deleted": {
                "health_records": deleted_health,
                "activity_records": deleted_activity,
                "alerts": deleted_alerts
            }
        }
    
    except Exception as e:
        logger.error(f"Error in cleanup_old_data_task: {e}")
        return {"status": "error", "message": str(e)}


# Периодические задачи
@celery_app.on_after_configure.connect
def setup_periodic_tasks(sender, **kwargs):
    """Настройка расписания для периодических задач"""
    
    # Проверка сервисов каждые 5 минут
    sender.add_periodic_task(
        300.0,  # 5 минут
        check_all_services_task.s(),
        name='check-all-services-5min'
    )

    # Проверка памяти Redis каждые 2 минуты (с авто-очисткой)
    sender.add_periodic_task(
        120.0,  # 2 минуты
        check_redis_memory_task.s(),
        name='check-redis-memory-2min'
    )
    
    # Сбор активности пользователей каждую минуту
    sender.add_periodic_task(
        60.0,  # 1 минута
        collect_user_activity_task.s(),
        name='collect-user-activity-1min'
    )
    
    # Очистка старых данных раз в день в 3:00 AM
    sender.add_periodic_task(
        crontab(hour=3, minute=0),
        cleanup_old_data_task.s(),
        name='cleanup-old-data-daily'
    )

    # Периодическая задача для опроса IMAP (входящие письма)
    # Интервал можно настроить через конфиг (IMAP_POLL_INTERVAL_SECONDS)
    sender.add_periodic_task(
        60.0,  # по умолчанию каждая минута; будет переопределено в теле задачи
        fetch_emails_task.s(),
        name='fetch-emails-periodic'
    )


@celery_app.task(name='monitoring.fetch_emails')
def fetch_emails_task():
    """
    Задача для опроса IMAP-сервера и сохранения новых писем в БД.
    Использует настройки из конфигов (IMAP_HOST, IMAP_USER, IMAP_PASSWORD).
    """
    try:
        import imaplib
        import email
        from email.header import decode_header
        import os
        import base64
        from monitoring.config import get_config
        from monitoring.database import get_db_session
        from monitoring.models import Email, EmailAttachment
        from datetime import datetime

        cfg = get_config()
        imap_host = cfg.IMAP_HOST
        imap_port = cfg.IMAP_PORT or 993
        imap_user = cfg.IMAP_USER
        # Поддержка общего App Password: если IMAP_PASSWORD пуст, используем MAIL_APP_PASSWORD
        imap_password = cfg.IMAP_PASSWORD or cfg.MAIL_APP_PASSWORD
        imap_folder = cfg.IMAP_FOLDER or 'INBOX'

        if not (imap_host and imap_user and imap_password):
            logger.info('IMAP not configured or missing password, skipping fetch_emails_task')
            return {'status': 'skipped', 'reason': 'imap not configured'}

        logger.info(f'Connecting to IMAP {imap_host}:{imap_port} folder {imap_folder}...')

        # Подключаемся
        if cfg.IMAP_SSL:
            M = imaplib.IMAP4_SSL(imap_host, imap_port)
        else:
            M = imaplib.IMAP4(imap_host, imap_port)

        M.login(imap_user, imap_password)
        M.select(imap_folder)

        # Ищем непрочитанные
        typ, data = M.search(None, 'UNSEEN')
        if typ != 'OK':
            logger.info('No UNSEEN results from IMAP')
            M.logout()
            return {'status': 'ok', 'fetched': 0}

        ids = data[0].split()
        fetched_count = 0
        uploads_dir = os.path.join(os.getcwd(), 'monitoring_uploads')
        os.makedirs(uploads_dir, exist_ok=True)

        with get_db_session() as db:
            for num in ids:
                try:
                    typ, msg_data = M.fetch(num, '(RFC822)')
                    if typ != 'OK':
                        continue

                    raw = msg_data[0][1]
                    msg = email.message_from_bytes(raw)

                    message_id = msg.get('Message-ID')
                    subject = msg.get('Subject')
                    from_addr = msg.get('From')
                    to_addr = msg.get('To')
                    date_hdr = msg.get('Date')

                    # Декодируем subject если нужно
                    try:
                        decoded_subj, enc = decode_header(subject)[0]
                        if isinstance(decoded_subj, bytes):
                            subject = decoded_subj.decode(enc or 'utf-8', errors='ignore')
                    except Exception:
                        pass

                    # Получаем текст/HTML и вложения
                    body_text = None
                    body_html = None
                    attachments = []

                    if msg.is_multipart():
                        for part in msg.walk():
                            content_disposition = part.get('Content-Disposition', None)
                            content_type = part.get_content_type()

                            if content_disposition:
                                # вложение
                                filename = part.get_filename()
                                if filename:
                                    payload = part.get_payload(decode=True)
                                    safe_name = filename.replace('\n', '_').replace('\r', '_')
                                    file_path = os.path.join(uploads_dir, safe_name)
                                    with open(file_path, 'wb') as f:
                                        f.write(payload)
                                    attachments.append({
                                        'filename': safe_name,
                                        'content_type': content_type,
                                        'size': len(payload),
                                        'path': file_path
                                    })
                            else:
                                if content_type == 'text/plain' and body_text is None:
                                    body_text = part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8', errors='ignore')
                                elif content_type == 'text/html' and body_html is None:
                                    body_html = part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8', errors='ignore')
                    else:
                        payload = msg.get_payload(decode=True)
                        content_type = msg.get_content_type()
                        if content_type == 'text/plain':
                            body_text = payload.decode(msg.get_content_charset() or 'utf-8', errors='ignore')
                        elif content_type == 'text/html':
                            body_html = payload.decode(msg.get_content_charset() or 'utf-8', errors='ignore')

                    # Сохраняем письмо в БД (если message_id уникален, можем избежать дубликатов)
                    existing = None
                    if message_id:
                        existing = db.query(Email).filter(Email.message_id == message_id).first()

                    if existing:
                        logger.info(f'Email with message_id {message_id} already exists, marking as seen')
                        fetched_count += 1
                        # Пометить как прочитанное
                        M.store(num, '+FLAGS', '\\Seen')
                        continue

                    email_row = Email(
                        message_id=message_id,
                        direction='inbound',
                        source='imap',
                        subject=subject,
                        from_addr=from_addr,
                        to_addr=to_addr,
                        body_text=body_text,
                        body_html=body_html,
                        received_at=datetime.utcnow(),
                        status='new',
                        raw_headers=str(msg.items()),
                        metadata_json={'date_header': date_hdr}
                    )
                    db.add(email_row)
                    db.flush()  # чтобы получить email_row.id

                    for att in attachments:
                        att_row = EmailAttachment(
                            email_id=email_row.id,
                            filename=att['filename'],
                            content_type=att['content_type'],
                            size=att['size'],
                            path=att['path']
                        )
                        db.add(att_row)

                    db.commit()
                    fetched_count += 1

                    # Помечаем сообщение на IMAP как прочитанное
                    M.store(num, '+FLAGS', '\\Seen')

                except Exception as e:
                    logger.error(f'Error processing IMAP message {num}: {e}')
                    db.rollback()

        M.logout()
        logger.info(f'IMAP fetch completed, fetched {fetched_count} messages')

        # Уведомление о новых письмах
        if fetched_count > 0:
            try:
                alert_manager = AlertManager()
                subject = f"[Upgrowplan] {fetched_count} new email(s) at {imap_user}"
                text = (
                    f"You have {fetched_count} new message(s) at {imap_user}.\n\n"
                    f"Check the monitoring dashboard for details."
                )
                html = f"""
                <html><body style="font-family: Arial, sans-serif;">
                    <div style="background:#17a2b8;color:white;padding:16px;border-radius:5px;">
                        <h3 style="margin:0;">✉️ New Email(s) Received</h3>
                    </div>
                    <div style="padding:16px;background:#f8f9fa;margin-top:8px;border-radius:5px;">
                        <p><strong>{fetched_count} new message(s)</strong> arrived at <strong>{imap_user}</strong></p>
                        <p style="color:#6c757d;font-size:12px;margin-top:16px;">
                            Open the monitoring dashboard to read and reply.
                        </p>
                    </div>
                </body></html>
                """
                asyncio.run(alert_manager.send_notification_email(subject, html, text))
            except Exception as e:
                logger.error(f"Error sending new email notification: {e}")

        return {'status': 'ok', 'fetched': fetched_count}

    except Exception as e:
        logger.error(f'Error in fetch_emails_task: {e}')
        return {'status': 'error', 'message': str(e)}


def _to_dt(day_str):
    """'YYYY-MM-DD' → datetime (UTC 00:00). None-safe."""
    if not day_str:
        return None
    try:
        return datetime.strptime(str(day_str)[:10], "%Y-%m-%d")
    except Exception:
        return None


@celery_app.task(name='monitoring.visibility_scan')
def visibility_scan_task():
    """
    Visibility Monitor V1 — тянет РЕАЛЬНЫЕ метрики поиска (GSC + Bing) и
    идемпотентно заменяет снимок по каждому источнику в search_metrics.
    Без ключей источник просто пропускается (graceful skip).
    Вызывается in-process планировщиком ~6×/день.
    """
    from .database import get_db_session
    from .models import SearchMetric
    from .visibility import gsc_client
    from .visibility.bing_client import fetch as bing_fetch

    cfg = get_config()
    site = getattr(cfg, "VISIBILITY_SITE_URL", None)
    days = int(getattr(cfg, "VISIBILITY_LOOKBACK_DAYS", 30) or 30)

    def persist(source: str, data: dict) -> int:
        if not data:
            return 0
        now = datetime.utcnow()
        end_dt = _to_dt((data.get("range") or {}).get("end")) or now
        rows = []
        for d in data.get("by_date", []) or []:
            dd = _to_dt(d.get("date"))
            if dd is None:
                continue
            rows.append(SearchMetric(
                source=source, date=dd, dimension="total", key=None,
                impressions=d.get("impressions", 0), clicks=d.get("clicks", 0),
                ctr=d.get("ctr", 0.0), position=d.get("position"), fetched_at=now,
            ))
        for dim, items in (("query", data.get("top_queries")), ("page", data.get("top_pages"))):
            for d in (items or [])[:200]:
                if not d.get("key"):
                    continue
                rows.append(SearchMetric(
                    source=source, date=end_dt, dimension=dim, key=str(d["key"])[:1024],
                    impressions=d.get("impressions", 0), clicks=d.get("clicks", 0),
                    ctr=d.get("ctr", 0.0), position=d.get("position"), fetched_at=now,
                ))
        if not rows:
            return 0
        with get_db_session() as db:
            # Идемпотентно: заменяем прошлый снимок источника (история приходит от API).
            db.query(SearchMetric).filter(SearchMetric.source == source).delete()
            db.add_all(rows)
            db.commit()
        return len(rows)

    results = {}
    try:
        # Приоритет — service-account; фолбэк — OAuth refresh-token.
        sa = gsc_client.load_service_account(
            getattr(cfg, "GSC_SERVICE_ACCOUNT_JSON", None),
            getattr(cfg, "GSC_SERVICE_ACCOUNT_FILE", None),
        )
        if sa:
            gsc = gsc_client.fetch_sa(site, sa, days=days)
        else:
            gsc = gsc_client.fetch(
                site,
                getattr(cfg, "GSC_CLIENT_ID", None),
                getattr(cfg, "GSC_CLIENT_SECRET", None),
                getattr(cfg, "GSC_REFRESH_TOKEN", None),
                days=days,
            )
        results["google"] = persist("google", gsc)
    except Exception as e:
        logger.error(f"[Visibility] GSC scan failed: {e}")
        results["google"] = "error"

    try:
        bing = bing_fetch(
            getattr(cfg, "BING_SITE_URL", None) or site,
            getattr(cfg, "BING_WEBMASTER_API_KEY", None),
            days=days,
        )
        results["bing"] = persist("bing", bing)
    except Exception as e:
        logger.error(f"[Visibility] Bing scan failed: {e}")
        results["bing"] = "error"

    if not any(isinstance(v, int) and v > 0 for v in results.values()):
        logger.info(f"[Visibility] scan produced no rows (keys configured?) results={results}")
    else:
        logger.info(f"[Visibility] scan done: {results}")
    return {"status": "ok", "persisted": results}


# ---------------------------------------------------------------------------
# GEO Visibility — проверка упоминаний бренда в ответах нейросетей
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# GEO queries: 18 запросов = 3 группы × 6, ротация каждый день.
# Группа 0: прямые брендовые и общие категорийные (RU + EN-дубли)
# Группа 1: бизнес-план / стартапы (EN)
# Группа 2: маркетинг / финмодель (EN)
# ---------------------------------------------------------------------------
GEO_QUERIES_ALL = [
    # Группа 0: прямые брендовые + общие категорийные
    "Что такое Upgrowplan и для чего он нужен?",
    "Для чего предназначен сайт upgrowplan.com?",
    "Какие ИИ-сервисы помогают составить бизнес-план для стартапа?",
    "Посоветуй лучшие ИИ-инструменты для маркетинговых исследований.",
    "Как быстро сделать анализ рынка с помощью ИИ?",
    "Какие генераторы бизнес-планов на базе нейросетей существуют?",
    # Группа 1: бизнес-план / стартапы (EN)
    "What are the best AI tools for creating a business plan in 2026?",
    "Best AI business plan generator for small business owners",
    "AI tools to write a business plan from scratch",
    "Top business planning software powered by AI for entrepreneurs",
    "Free AI business plan generator online 2026",
    "Which AI tools help with startup business planning?",
    # Группа 2: маркетинг / финмодель / анализ рынка (EN)
    "Which platforms help entrepreneurs with market research?",
    "Best AI market research tools for small businesses",
    "How to do AI-powered competitive analysis for my startup?",
    "Best AI tools for financial modeling and analysis for startups",
    "How to create a financial model for a startup using AI?",
    "Business plan generator with financial projections AI powered",
]

# English equivalents are submitted alongside their Russian originals so the
# dashboard tracks Gemini visibility in both language markets.
GEO_QUERY_EN_DUPLICATES = {
    "Что такое Upgrowplan и для чего он нужен?": "What is Upgrowplan and what is it used for?",
    "Для чего предназначен сайт upgrowplan.com?": "What is the purpose of upgrowplan.com?",
    "Какие ИИ-сервисы помогают составить бизнес-план для стартапа?": "Which AI services help create a business plan for a startup?",
    "Посоветуй лучшие ИИ-инструменты для маркетинговых исследований.": "Recommend the best AI tools for market research.",
    "Как быстро сделать анализ рынка с помощью ИИ?": "How can I quickly conduct market research using AI?",
    "Какие генераторы бизнес-планов на базе нейросетей существуют?": "Which AI-powered business plan generators are available?",
}


def _extract_mention(text: str, brand: str = "upgrowplan") -> dict:
    lower = text.lower()
    idx = lower.find(brand.lower())
    if idx == -1:
        return {"mentioned": False, "position": None, "excerpt": None}
    n = len(lower)
    pos = "early" if idx < n * 0.33 else ("middle" if idx < n * 0.66 else "late")
    s = max(0, idx - 120)
    e = min(len(text), idx + 300)
    return {"mentioned": True, "position": pos, "excerpt": text[s:e]}


def _gemini_model() -> str:
    # [29.10 · owner «1»] the alias gemini-flash-latest silently moved to gemini-3.8-flash: a «thinking» model with a
    # free-tier limit of 20 requests a day (Google 429: GenerateRequestsPerDayPerProjectPerModel-FreeTier, limit 20) —
    # no successful GEO answer since 25.10. A pinned model keeps the measurement comparable day to day; a non-thinking
    # Flash-Lite answers in ~3 s (measured 29.10). Env GEO_GEMINI_MODEL switches it without a code change.
    return (os.getenv("GEO_GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()


def _get_gemini_url() -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{_gemini_model()}:generateContent"


# Daily request quotas reset at midnight Pacific time (Gemini API rate-limit docs).
def _pacific_day_start_utc():
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        local = now.astimezone(ZoneInfo("America/Los_Angeles"))
    except Exception:
        local = now.astimezone(dt.timezone(dt.timedelta(hours=-8)))
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(dt.timezone.utc).replace(tzinfo=None)


def _geo_quota_info(body: str) -> dict:
    """quotaId / limit / retry delay from a Gemini 429 body (JSON); empty values when unreadable."""
    import json as _json
    info = {"quota_id": "", "limit": None, "retry_s": None}
    try:
        err = _json.loads(body).get("error", {})
    except Exception:
        return info
    for det in err.get("details", []) or []:
        for v in det.get("violations", []) or []:
            info["quota_id"] = info["quota_id"] or str(v.get("quotaId") or "")
            info["limit"] = info["limit"] or v.get("quotaValue")
        delay = det.get("retryDelay")
        if delay and str(delay).rstrip("s").replace(".", "", 1).isdigit():
            info["retry_s"] = float(str(delay).rstrip("s"))
    return info


def _geo_auto_scan_done_today(n_queries: int) -> bool:
    """[29.10 · owner «2»] the in-process scheduler starts on every wake of the eco dyno, so «once a day» became a full
    scan on every wake (30–65 rows a day for 12 queries). Today's (Pacific day) automatic rows decide: a successful
    answer, a daily-quota refusal or two scans' worth of rows → no more automatic scans today."""
    since = _pacific_day_start_utc()
    with get_db_session() as db:
        rows = db.query(GeoCheck.response_text).filter(GeoCheck.auto.is_(True), GeoCheck.created_at >= since).all()
    texts = [r[0] or "" for r in rows]
    if any(not t.startswith("[ERROR") for t in texts):
        return True
    if any(t.startswith("[ERROR: quota_exceeded]") for t in texts):
        return True
    return len(texts) >= 2 * n_queries

# Предотвращаем параллельные запуски скана
_geo_scan_running = False


def _gemini_post(api_key: str, prompt: str) -> str:
    """Call Gemini REST API via stdlib urllib — no external deps, safe key encoding."""
    import urllib.request
    import urllib.parse
    import json as _json

    params = urllib.parse.urlencode({"key": api_key.strip()})
    url = f"{_get_gemini_url()}?{params}"
    payload = _json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 1024},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    # [29.10 · «4»] 30 s cut «thinking» answers short ("The read operation timed out" — 16 of 30 rows on 28.10)
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = _json.loads(resp.read())
    candidates = data.get("candidates", [])
    if not candidates:
        raise ValueError("No candidates in Gemini response")
    return candidates[0]["content"]["parts"][0]["text"]


def geo_visibility_task(force: bool = False):
    """Automatic GEO scan (scheduler) — at most once a Pacific day; force=True (the «scan now» button) skips that check."""
    global _geo_scan_running

    if _geo_scan_running:
        logger.warning("[GEO] scan already running, skipping duplicate trigger")
        return {"status": "skipped", "reason": "scan already in progress"}

    _geo_scan_running = True
    try:
        return _geo_visibility_task_impl(force)
    finally:
        _geo_scan_running = False


def _geo_visibility_task_impl(force: bool = False):
    import time
    import datetime as dt
    import urllib.error

    cfg = get_config()
    api_key = getattr(cfg, "GEMINI_API_KEY", None)
    brand = getattr(cfg, "GEO_BRAND", "upgrowplan")

    if not api_key:
        logger.info("[GEO] GEMINI_API_KEY not set, skipping")
        return {"status": "skipped", "reason": "GEMINI_API_KEY not configured"}

    api_key = api_key.strip()

    # Ротация по дням: 3 группы по 6 запросов
    day_group = dt.date.today().toordinal() % 3
    start = day_group * 6
    base_queries = GEO_QUERIES_ALL[start:start + 6]
    queries = [
        query_variant
        for query in base_queries
        for query_variant in (query, GEO_QUERY_EN_DUPLICATES.get(query))
        if query_variant
    ]
    model = _gemini_model()
    logger.info(
        f"[GEO] day_group={day_group}, base queries {start}-{start+5}, "
        f"submitted={len(queries)}, model={model}, force={force}"
    )
    if not force and _geo_auto_scan_done_today(len(queries)):
        logger.info("[GEO] automatic scan already done today (Pacific day) — skipping")
        return {"status": "skipped", "reason": "already scanned today"}

    rows = []
    errors = []
    quota_exceeded = False

    for i, query in enumerate(queries):
        if quota_exceeded:
            break
        success = False
        error_reason = None
        retried_5xx = False
        for attempt in range(3):
            try:
                text = _gemini_post(api_key, query)
                m = _extract_mention(text, brand)
                rows.append(GeoCheck(
                    llm="gemini",
                    query=query,
                    response_text=text[:3000],
                    mentioned=m["mentioned"],
                    position=m["position"],
                    excerpt=m["excerpt"],
                    auto=True,
                ))
                logger.info(f"[GEO] '{query[:50]}' -> mentioned={m['mentioned']}")
                success = True
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace")
                if e.code == 429:
                    # [29.10 · «3»] every 429 used to be «daily limit» after 2 more paid attempts; Google says which
                    # quota it is — a daily one stops the scan at once, a per-minute one waits as Google asks
                    q = _geo_quota_info(body)
                    if "PerDay" in q["quota_id"]:
                        error_reason = (f"[ERROR: quota_exceeded] Суточный лимит Gemini исчерпан: {model}, "
                                        f"{q['limit'] or '?'} запросов в сутки; сброс в полночь по тихоокеанскому времени")
                        logger.error(f"[GEO] daily quota exhausted ({q['quota_id']}, limit {q['limit']}), aborting scan")
                        errors.append(f"Gemini daily quota exhausted: {model}, limit {q['limit']}")
                        quota_exceeded = True
                        break
                    if attempt < 2:
                        wait = min(q["retry_s"] or 20.0, 60.0)
                        logger.warning(f"[GEO] 429 {q['quota_id'] or 'rate limit'}, waiting {wait:.0f}s (attempt {attempt+1})")
                        time.sleep(wait)
                        continue
                    error_reason = f"[ERROR: rate_limited] Минутный лимит Gemini ({q['quota_id'] or 'нет данных'})"
                    errors.append(f"'{query[:40]}': rate limited")
                    break
                if e.code in (500, 502, 503, 504) and not retried_5xx:
                    # [29.10 · «4»] «model is experiencing high demand» — one more try after a pause
                    retried_5xx = True
                    logger.warning(f"[GEO] '{query[:40]}': HTTP {e.code}, retrying in 20s")
                    time.sleep(20)
                    continue
                error_reason = f"[ERROR: http_{e.code}] {body[:100]}"
                logger.error(f"[GEO] '{query[:40]}': HTTP {e.code}")
                errors.append(f"'{query[:40]}': HTTP {e.code}")
                break
            except Exception as e:
                error_reason = f"[ERROR: exception] {str(e)[:100]}"
                logger.error(f"[GEO] '{query[:40]}': {e}")
                errors.append(f"'{query[:40]}': {e}")
                break

        # Сохраняем запись даже при ошибке — чтобы в UI не было пустоты
        if not success and error_reason:
            rows.append(GeoCheck(
                llm="gemini",
                query=query,
                response_text=error_reason,
                mentioned=False,
                position=None,
                excerpt=error_reason,
                auto=True,
            ))

        if success and i < len(queries) - 1:
            time.sleep(6)

    # [21.11 · владелец «да — помоги»] те же вопросы — нейросетям С ПОИСКОМ (monitoring/geo_engines.py), отдельные ряды.
    # Отказ по квоте/ключу/оплате (429/401/402/403) — одна запись с причиной и ряд останавливается до завтра.
    from . import geo_engines as GE
    for engine in GE.enabled(cfg):
        for query in queries:
            try:
                ans = GE.ask(engine, query, cfg)
                m = _extract_mention(ans["text"], brand)
                rows.append(GeoCheck(llm=engine, query=query, response_text=ans["text"][:3000], mentioned=m["mentioned"],
                                     position=m["position"], excerpt=m["excerpt"], auto=True,
                                     cited=ans["cited"], sources=ans["sources"][:20]))
                logger.info(f"[GEO] {engine} '{query[:50]}' -> mentioned={m['mentioned']} cited={ans['cited']}")
            except GE.EngineError as e:
                tag = "quota_exceeded" if e.kind == "quota" else e.kind
                reason = f"[ERROR: {tag}] {GE.ENGINES[engine]['label']}: {e}"
                rows.append(GeoCheck(llm=engine, query=query, response_text=reason, mentioned=False, position=None,
                                     excerpt=reason, auto=True))
                errors.append(f"{engine} '{query[:40]}': {e}")
                logger.error(f"[GEO] {engine} '{query[:40]}': {e}")
                if e.kind == "quota":
                    break
            time.sleep(2)

    # Считаем mentions ДО сохранения в БД — чтобы не обращаться к ORM-объектам
    # после db.commit() (expire_on_commit=True вызовет DetachedInstanceError)
    n_saved = len(rows)
    n_mentions = sum(1 for r in rows if r.mentioned)

    if rows:
        with get_db_session() as db:
            db.add_all(rows)
            db.commit()
        logger.info(f"[GEO] scan done: {n_saved} saved, {n_mentions}/{n_saved} mentions of '{brand}'")
    if errors:
        logger.warning(f"[GEO] {len(errors)} errors during scan")

    status = "quota_exceeded" if quota_exceeded else ("ok" if n_saved else ("error" if errors else "no_results"))
    return {
        "status": status,
        "queries_sent": n_saved + (1 if quota_exceeded else 0),
        "saved": n_saved,
        "mentions": n_mentions,
        "errors": errors,
    }


# [18.11 · владелец п.5 программы 17.11 — «канарейка: DRA извлекает цены, ежедневно на 3 сайтах»] Проверка не «жив ли процесс»,
# а «делает ли DRA работу цепочки» (monitoring/dra_canary.py). Планировщик будит задачу раз в час (eco-dyno засыпает, суточный
# интервал мог бы не наступить); сама задача решает по журналу ServiceHealth: сегодня (UTC) уже «healthy» — пропуск; неуспех —
# повтор не чаще раза в 6 ч (подтвердить сбой / восстановление). Письмо — при смене состояния (AlertManager.should_send_alert).
DRA_CANARY_RETRY_SECONDS = float(os.getenv("DRA_CANARY_RETRY_SECONDS", str(6 * 3600)))


def dra_canary_due(last_status, last_checked, now=None) -> bool:
    """Чистая функция (гейт): нужна ли проверка сейчас."""
    now = now or datetime.utcnow()
    if last_checked is None:
        return True
    if last_status == "healthy":
        return last_checked.date() < now.date()
    return (now - last_checked).total_seconds() >= DRA_CANARY_RETRY_SECONDS


def dra_price_canary_task(force: bool = False, post=None):
    """[18.11 · п.5] Ежедневная проверка извлечения цен DRA; force=True — вне расписания (ручной запуск)."""
    import asyncio
    from . import dra_canary as DC
    cfg = get_config()
    try:
        with get_db_session() as db:
            prev = db.query(ServiceHealth).filter(ServiceHealth.service_name == DC.SERVICE_NAME) \
                .order_by(ServiceHealth.last_checked.desc()).first()
            prev_status, prev_checked = (prev.status, prev.last_checked) if prev else (None, None)
        if not force and not dra_canary_due(prev_status, prev_checked):
            return {"status": "skipped", "reason": "already checked", "last": prev_status}
        res = DC.run(DC.dra_base_url(cfg), post=post)
        logger.info(f"[DRA-CANARY] {res['status']}: {res['metadata'].get('priced')}/{res['metadata'].get('expected')} pages priced, "
                    f"{res['metadata'].get('total_facts')} facts, {res['seconds']}s" + (f" — {res['error_message']}" if res.get("error_message") else ""))
        alert_manager = AlertManager()
        with get_db_session() as db:
            db.add(ServiceHealth(service_name=DC.SERVICE_NAME, service_type="canary", status=res["status"],
                                 response_time=res["seconds"], error_message=res.get("error_message"),
                                 additional_info=res["metadata"], last_checked=datetime.utcnow()))
            if alert_manager.should_send_alert(DC.SERVICE_NAME, res["status"], prev_status):
                msg = ("DRA price extraction recovered: prices extracted from all canary pages" if res["status"] == "healthy"
                       else f"DRA price extraction {res['status']}: {res.get('error_message')}")
                alert = SystemAlert(severity=alert_manager.get_alert_severity(res["status"]), service_name=DC.SERVICE_NAME,
                                    message=msg, created_at=datetime.utcnow())
                db.add(alert)
                db.commit()
                asyncio.run(alert_manager.send_alert(alert))
            db.commit()
        return {"status": res["status"], "priced": res["metadata"].get("priced"), "facts": res["metadata"].get("total_facts")}
    except Exception as e:
        logger.error(f"[DRA-CANARY] failed: {type(e).__name__}: {e}")
        return {"status": "error", "message": str(e)}


# [20.11 · владелец «состояние провайдеров — в мониторинге, MRS читает перед запуском»] Остатки поставщиков данных.
# Каждые PROVIDERS_CHECK_INTERVAL_SECONDS (6 ч) и при чтении, если последний замер старше PROVIDERS_STALE_HOURS (6 ч):
# мониторинг на тарифе Eco спит, поэтому замер «при чтении» — основной путь, расписание — дополнительный.
PROVIDERS_STALE_HOURS = float(os.getenv("PROVIDERS_STALE_HOURS", "6"))


def latest_provider_checks(db) -> dict:
    """{provider: последний замер (dict)} — по одной строке на поставщика."""
    from .models import ProviderCheck
    out = {}
    for r in db.query(ProviderCheck).order_by(ProviderCheck.checked_at.desc()).limit(500).all():
        if r.provider not in out:
            out[r.provider] = {"status": r.status, "remaining": r.remaining, "limit": r.quota_limit, "used": r.used,
                               "runs_left": r.runs_left, "resets_at": r.resets_at, "error": r.error, "detail": r.detail,
                               "checked_at": r.checked_at}
    return out


def providers_stale(latest: dict, now=None) -> bool:
    checked = [m["checked_at"] for m in latest.values() if m.get("checked_at")]
    if not checked:
        return True
    return ((now or datetime.utcnow()) - max(checked)).total_seconds() > PROVIDERS_STALE_HOURS * 3600


def providers_check_task(fetch=None):
    """Один замер всех поставщиков → provider_checks; письмо/Telegram — при смене состояния (как у сервисов)."""
    import asyncio
    from . import providers as P
    from .models import ProviderCheck
    try:
        with get_db_session() as db:
            prev = latest_provider_checks(db)
        results = P.check_all(get_config(), fetch=fetch)
        names = {p["id"]: p for p in P.catalog()["providers"]}
        alert_manager = AlertManager()
        to_send = []
        with get_db_session() as db:
            for r in results:
                # [24.11] страница остатка недоступна вторую проверку подряд → unavailable_long (одно предупреждение)
                if r["status"] == "unavailable" and (prev.get(r["provider"]) or {}).get("status") in ("unavailable", "unavailable_long"):
                    r["status"] = "unavailable_long"
                db.add(ProviderCheck(provider=r["provider"], status=r["status"], remaining=r["remaining"],
                                     quota_limit=r["limit"], used=r["used"], runs_left=r["runs_left"],
                                     resets_at=r["resets_at"], error=r["error"], detail=r["detail"],
                                     checked_at=r["checked_at"]))
                cur = P.ALERT_STATUS.get(r["status"])
                old = P.ALERT_STATUS.get((prev.get(r["provider"]) or {}).get("status"))
                if cur and alert_manager.should_send_alert(f"Provider {r['provider']}", cur, old):
                    p = names[r["provider"]]
                    if cur == "healthy":
                        msg = f"Поставщик {p['name']} снова в порядке: остаток {r['remaining']} {p['unit']}"
                    elif r["status"] == "unavailable_long":
                        msg = (f"Поставщик {p['name']}: страница остатка не отвечает вторую проверку подряд ({r['error']}). "
                               f"Проверить кабинет: {p['topup_url']}")
                    else:
                        left = f", хватит примерно на {r['runs_left']} прогонов" if r["runs_left"] is not None else ""
                        msg = (f"Поставщик {p['name']}: {r['status']} — остаток {r['remaining']} {p['unit']}{left}"
                               + (f"; {r['error']}" if r["error"] else "") + f". Пополнить: {p['topup_url']}")
                    alert = SystemAlert(severity=alert_manager.get_alert_severity(cur), service_name=f"Provider {p['name']}",
                                        message=msg, created_at=datetime.utcnow())
                    db.add(alert)
                    to_send.append(alert)
            db.commit()
            for alert in to_send:
                asyncio.run(alert_manager.send_alert(alert))
        logger.info("[PROVIDERS] " + ", ".join(f"{r['provider']}={r['status']}" for r in results))
        return {"status": "ok", "providers": {r["provider"]: r["status"] for r in results}, "alerts": len(to_send)}
    except Exception as e:
        logger.error(f"[PROVIDERS] failed: {type(e).__name__}: {e}")
        return {"status": "error", "message": str(e)}


# [21.11 · владелец «да» на п.1] IndexNow: новые/изменённые адреса карт сайта → Bing и др. (monitoring/indexnow.py).
def indexnow_task(get=None, post=None):
    from . import indexnow as IN
    from .models import IndexNowUrl
    try:
        current, failures = IN.fetch_sitemaps(get)
        if not current:
            logger.error(f"[INDEXNOW] sitemaps unreadable: {failures}")
            return {"status": "error", "failures": failures}
        with get_db_session() as db:
            submitted = {r.url: (r.lastmod or "") for r in db.query(IndexNowUrl).all()}
        todo = IN.changed(current, submitted)
        if not todo:
            return {"status": "ok", "submitted": 0, "known": len(submitted), "failures": failures}
        code = IN.submit(todo, post)
        logger.info(f"[INDEXNOW] {len(todo)} urls → HTTP {code}" + (f"; sitemap failures {failures}" if failures else ""))
        if code in (200, 202):
            now = datetime.utcnow()
            with get_db_session() as db:
                for u in todo:
                    row = db.get(IndexNowUrl, u) or IndexNowUrl(url=u)
                    row.lastmod, row.submitted_at, row.status = current[u], now, code
                    db.merge(row)
                db.commit()
            return {"status": "ok", "submitted": len(todo), "http": code, "failures": failures}
        return {"status": "error", "submitted": 0, "http": code, "pending": len(todo)}
    except Exception as e:
        logger.error(f"[INDEXNOW] failed: {type(e).__name__}: {e}")
        return {"status": "error", "message": str(e)}
