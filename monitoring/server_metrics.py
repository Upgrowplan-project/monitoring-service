"""[01.12.2026 · владелец «1 A / 2 ок / 3 Healthchecks.io»] Параметры сервера Hetzner (upgrowplan-prod-1) во вкладке «Здоровье системы».

Скрипт на сервере (D:/UpgrowPlan/infra/server/upgrowplan-metrics.py) раз в 5 минут присылает снимок (POST /api/monitoring/server-metrics,
X-Ingest-Token). Здесь — правила (пороги утверждены владельцем 01.12; «всплеск 5xx» зафиксирован до кода: ≥ 10 ответов 5xx у сервиса
за интервал) и тревоги при смене состояния (AlertManager.should_send_alert — те же, что у проверок сервисов). Состояние проверок — в
своей таблице server_check_state, а не в service_health, чтобы не засорять список сервисов на вкладке.
"""
from typing import Any, Dict, List, Optional

HEALTHY, DEGRADED, DOWN = "healthy", "degraded", "down"
_ORDER = {HEALTHY: 0, DEGRADED: 1, DOWN: 2}

# пороги (01.12, владелец «ок»)
DISK_WARN_PCT, DISK_CRIT_PCT = 80.0, 90.0
MEM_WARN_MB, MEM_CRIT_MB = 400.0, 200.0
SWAP_WARN_MB = 1024.0
LOAD15_PER_CORE = 1.5            # 3.0 на 2 ядра
REBOOT_WARN_DAYS = 3.0
CONTAINER_MEM_WARN_PCT = 90.0
BACKUP_WARN_HOURS = 26.0
CERT_WARN_DAYS, CERT_CRIT_DAYS = 14.0, 3.0
HTTP_5XX_WARN = 10               # ответов 5xx у сервиса за интервал скрипта (5 мин)
STALE_SECONDS = 15 * 60          # снимок старше — «данные не приходят»


def _num(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _check(status: str, message: str) -> Dict[str, str]:
    return {"status": status, "message": message}


def evaluate(p: Dict[str, Any], prev: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, str]]:
    """Снимок → {название проверки: {status, message}}. prev — прошлый снимок (для роста числа перезапусков)."""
    out: Dict[str, Dict[str, str]] = {}

    disk = _num((p.get("disk") or {}).get("used_pct"))
    if disk is not None:
        s = DOWN if disk > DISK_CRIT_PCT else DEGRADED if disk > DISK_WARN_PCT else HEALTHY
        out["Сервер: диск"] = _check(s, f"занято {disk:.0f} % диска")

    mem = p.get("memory") or {}
    avail = _num(mem.get("available_mb"))
    if avail is not None:
        s = DOWN if avail < MEM_CRIT_MB else DEGRADED if avail < MEM_WARN_MB else HEALTHY
        out["Сервер: память"] = _check(s, f"свободно {avail:.0f} МБ памяти")
    swap = _num(mem.get("swap_used_mb"))
    if swap is not None:
        out["Сервер: подкачка"] = _check(DEGRADED if swap > SWAP_WARN_MB else HEALTHY, f"подкачка занята на {swap:.0f} МБ")

    cpu = p.get("cpu") or {}
    load15, cores = _num(cpu.get("load15")), _num(cpu.get("cores")) or 1.0
    if load15 is not None:
        limit = LOAD15_PER_CORE * cores
        out["Сервер: нагрузка"] = _check(DEGRADED if load15 > limit else HEALTHY,
                                        f"средняя нагрузка за 15 мин {load15:.2f} (предел {limit:.1f} на {cores:.0f} ядра)")

    rdays = _num(p.get("reboot_required_days"))
    out["Сервер: перезагрузка"] = (
        _check(DEGRADED, f"после обновлений нужна перезагрузка — ждёт {rdays:.1f} дн.") if rdays is not None and rdays > REBOOT_WARN_DAYS
        else _check(HEALTHY, "перезагрузка не требуется" if rdays is None else f"перезагрузка ждёт {rdays:.1f} дн."))

    prev_restarts = {c.get("name"): c.get("restarts") for c in ((prev or {}).get("containers") or [])}
    for c in p.get("containers") or []:
        name = c.get("name") or "?"
        state = c.get("state") or "missing"
        if state != "running":
            out[f"Контейнер: {name}"] = _check(DOWN, f"{name} не работает (состояние: {state})")
            continue
        r_now, r_prev = c.get("restarts"), prev_restarts.get(name)
        mem_pct = _num(c.get("mem_pct"))
        if isinstance(r_now, int) and isinstance(r_prev, int) and r_now > r_prev:
            out[f"Контейнер: {name}"] = _check(DEGRADED, f"{name} перезапускался: {r_now - r_prev} раз за интервал")
        elif mem_pct is not None and mem_pct > CONTAINER_MEM_WARN_PCT:
            out[f"Контейнер: {name}"] = _check(DEGRADED, f"{name} занял {mem_pct:.0f} % своего предела памяти — может упасть")
        else:
            out[f"Контейнер: {name}"] = _check(HEALTHY, f"{name} работает")

    if "backup" in p:
        b = p.get("backup") or {}
        age = _num(b.get("age_hours"))
        if age is None:
            out["Копия базы"] = _check(DOWN, "ночной копии базы нет")
        else:
            out["Копия базы"] = _check(DEGRADED if age > BACKUP_WARN_HOURS else HEALTHY,
                                       f"последняя копия {age:.0f} ч назад, {(_num(b.get('size_mb')) or 0):.1f} МБ")

    for cert in p.get("certificates") or []:
        dom = cert.get("domain") or cert.get("app") or "?"
        days = _num(cert.get("days_left"))
        if days is None:
            out[f"Сертификат: {dom}"] = _check(DOWN, f"сертификат {dom} не найден")
        else:
            s = DOWN if days < CERT_CRIT_DAYS else DEGRADED if days < CERT_WARN_DAYS else HEALTHY
            out[f"Сертификат: {dom}"] = _check(s, f"сертификат {dom}: осталось {days:.0f} дн.")

    for h in p.get("http") or []:
        app = h.get("app") or "?"
        e5 = int(h.get("errors_5xx") or 0)
        out[f"Ошибки 5xx: {app}"] = _check(DEGRADED if e5 >= HTTP_5XX_WARN else HEALTHY,
                                          f"{app}: {e5} ответов 5xx из {int(h.get('requests') or 0)} за {int(h.get('interval_s') or 0) // 60} мин")
    return out


def overall(checks: Dict[str, Dict[str, str]]) -> str:
    worst = HEALTHY
    for c in checks.values():
        if _ORDER.get(c["status"], 0) > _ORDER[worst]:
            worst = c["status"]
    return worst


def history_point(collected_at: str, p: Dict[str, Any]) -> Dict[str, Any]:
    """Сжатая точка для графиков 24 ч."""
    mem = p.get("memory") or {}
    return {
        "t": collected_at,
        "load1": (p.get("cpu") or {}).get("load1"),
        "cpu_busy_pct": (p.get("cpu") or {}).get("busy_pct"),
        "mem_used_pct": mem.get("used_pct"),
        "mem_available_mb": mem.get("available_mb"),
        "swap_used_mb": mem.get("swap_used_mb"),
        "disk_used_pct": (p.get("disk") or {}).get("used_pct"),
        "containers_mem_mb": {c.get("name"): c.get("mem_mb") for c in (p.get("containers") or [])},
    }


def validate(p: Any) -> List[str]:
    """Минимальная проверка формы снимка — что принять нельзя."""
    errs = []
    if not isinstance(p, dict):
        return ["тело — не объект"]
    for k in ("host", "collected_at"):
        if not p.get(k):
            errs.append(f"нет поля {k}")
    for k in ("cpu", "memory", "disk"):
        if k in p and not isinstance(p[k], dict):
            errs.append(f"{k} — не объект")
    for k in ("containers", "certificates", "http"):
        if k in p and not isinstance(p[k], list):
            errs.append(f"{k} — не список")
    return errs
