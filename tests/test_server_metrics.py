"""[01.12.2026 · владелец «1 A / 2 ок / 3 Healthchecks.io»] Параметры сервера Hetzner во вкладке «Здоровье системы».

Пороги утверждены владельцем 01.12 (диск > 80 / 90 %, свободно < 400 / 200 МБ, подкачка > 1 ГБ, нагрузка за 15 мин > 1.5 × ядер,
перезагрузка ждёт > 3 дн., контейнер не работает / перезапускался / > 90 % своей памяти, копия > 26 ч, сертификат < 14 / 3 дн.;
«всплеск 5xx» зафиксирован до кода — ≥ 10 за интервал). Приём — только с X-Ingest-Token; тревога — только при смене состояния
проверки (как у проверок сервисов), восстановление — отдельным сообщением; список сервисов вкладки не засоряется.
Офлайн, временная SQLite (tests/conftest.py)."""
import copy
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ.setdefault("JWT_SECRET", "test-secret-server-metrics")
os.environ.setdefault("MONITORING_INGEST_TOKEN", "test-ingest")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from monitoring import server_metrics as SM  # noqa: E402

BASE = {
    "host": "test-host",
    "collected_at": "2026-12-01T10:00:00+00:00",
    "cpu": {"cores": 2, "load1": 0.3, "load5": 0.3, "load15": 0.3, "busy_pct": 5.0},
    "memory": {"total_mb": 3819, "available_mb": 2400, "used_pct": 37.0, "swap_total_mb": 2047, "swap_used_mb": 0},
    "disk": {"total_gb": 40.0, "used_gb": 8.0, "used_pct": 20.0},
    "reboot_required_days": None,
    "containers": [{"name": "mrs", "state": "running", "restarts": 0, "mem_mb": 120, "mem_limit_mb": 900, "mem_pct": 13.3},
                   {"name": "postgres", "state": "running", "restarts": 0, "mem_mb": 70, "mem_limit_mb": 3819, "mem_pct": 1.8}],
    "backup": {"last_at": "2026-12-01T02:15:00+00:00", "age_hours": 8.0, "size_mb": 5.7},
    "certificates": [{"app": "mrs", "domain": "mrs.upgrowplan.com", "days_left": 89.0}],
    "http": [{"app": "mrs", "requests": 500, "errors_5xx": 0, "interval_s": 300}],
}


def snap(**changes):
    p = copy.deepcopy(BASE)
    for path, val in changes.items():
        cur = p
        keys = path.split("__")
        for k in keys[:-1]:
            cur = cur[int(k)] if isinstance(cur, list) else cur[k]
        last = keys[-1]
        if isinstance(cur, list):
            cur[int(last)] = val
        else:
            cur[last] = val
    return p


def st(checks, name):
    return checks[name]["status"]


# ── правила ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_all_fine_is_healthy():
    c = SM.evaluate(BASE)
    assert SM.overall(c) == "healthy" and all(v["status"] == "healthy" for v in c.values())
    assert {"Сервер: диск", "Сервер: память", "Сервер: подкачка", "Сервер: нагрузка", "Сервер: перезагрузка", "Контейнер: mrs",
            "Контейнер: postgres", "Копия базы", "Сертификат: mrs.upgrowplan.com", "Ошибки 5xx: mrs"} <= set(c)


@pytest.mark.parametrize("pct,expected", [(80.0, "healthy"), (80.1, "degraded"), (90.0, "degraded"), (90.1, "down")])
def test_disk(pct, expected):
    assert st(SM.evaluate(snap(disk__used_pct=pct)), "Сервер: диск") == expected


@pytest.mark.parametrize("mb,expected", [(400, "healthy"), (399, "degraded"), (200, "degraded"), (199, "down")])
def test_memory(mb, expected):
    assert st(SM.evaluate(snap(memory__available_mb=mb)), "Сервер: память") == expected


def test_swap_and_load_and_reboot():
    assert st(SM.evaluate(snap(memory__swap_used_mb=1025)), "Сервер: подкачка") == "degraded"
    assert st(SM.evaluate(snap(cpu__load15=3.01)), "Сервер: нагрузка") == "degraded"
    assert st(SM.evaluate(snap(cpu__load15=3.0)), "Сервер: нагрузка") == "healthy"
    assert st(SM.evaluate(snap(reboot_required_days=3.5)), "Сервер: перезагрузка") == "degraded"
    assert st(SM.evaluate(snap(reboot_required_days=1.0)), "Сервер: перезагрузка") == "healthy"


def test_containers():
    assert st(SM.evaluate(snap(containers__0__state="exited")), "Контейнер: mrs") == "down"
    assert st(SM.evaluate(snap(containers__0__state="missing")), "Контейнер: mrs") == "down"
    assert st(SM.evaluate(snap(containers__0__mem_pct=91.0)), "Контейнер: mrs") == "degraded"
    restarted = SM.evaluate(snap(containers__0__restarts=2), prev=BASE)
    assert st(restarted, "Контейнер: mrs") == "degraded" and "2 раз" in restarted["Контейнер: mrs"]["message"]
    assert st(SM.evaluate(snap(containers__0__restarts=2), prev=snap(containers__0__restarts=2)), "Контейнер: mrs") == "healthy"


def test_backup_cert_http():
    assert st(SM.evaluate(snap(backup__age_hours=26.5)), "Копия базы") == "degraded"
    assert st(SM.evaluate(snap(backup={"last_at": None, "age_hours": None, "size_mb": None})), "Копия базы") == "down"
    assert st(SM.evaluate(snap(certificates__0__days_left=13.0)), "Сертификат: mrs.upgrowplan.com") == "degraded"
    assert st(SM.evaluate(snap(certificates__0__days_left=2.0)), "Сертификат: mrs.upgrowplan.com") == "down"
    assert st(SM.evaluate(snap(http__0__errors_5xx=9)), "Ошибки 5xx: mrs") == "healthy"
    assert st(SM.evaluate(snap(http__0__errors_5xx=10)), "Ошибки 5xx: mrs") == "degraded"


def test_validate():
    assert SM.validate(BASE) == []
    assert SM.validate({"collected_at": "x"}) == ["нет поля host"]
    assert "containers — не список" in SM.validate({**BASE, "containers": {}})


# ── приём, тревоги, выдача ──────────────────────────────────────────────────────────────────────────────────────────

def _client(monkeypatch, sent):
    import main
    from monitoring.database import Base, engine
    from monitoring import alerting
    Base.metadata.create_all(bind=engine)

    async def fake_send(self, alert):
        sent.append((alert.service_name, alert.severity, alert.message))
    monkeypatch.setattr(alerting.AlertManager, "send_alert", fake_send)
    return TestClient(main.app)


HDR = {"X-Ingest-Token": "test-ingest"}


def _post(c, p):
    return c.post("/api/monitoring/server-metrics", json=p, headers=HDR)


def test_ingest_requires_token(monkeypatch):
    c = _client(monkeypatch, [])
    assert c.post("/api/monitoring/server-metrics", json=BASE).status_code == 401
    assert c.post("/api/monitoring/server-metrics", json=BASE, headers={"X-Ingest-Token": "wrong"}).status_code == 401
    assert _post(c, {"collected_at": "x"}).status_code == 422


def test_alert_only_on_change_and_recovery(monkeypatch):
    sent = []
    c = _client(monkeypatch, sent)
    host = "alert-host"
    t = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)

    def at(minutes, **ch):
        return {**snap(**ch), "host": host, "collected_at": (t + timedelta(minutes=minutes)).isoformat()}

    r = _post(c, at(0))
    assert r.status_code == 200 and r.json()["alerts"] == 0 and r.json()["overall"] == "healthy"
    r = _post(c, at(5, disk__used_pct=85.0))
    assert r.json()["alerts"] == 1 and sent[-1][0] == "Сервер: диск" and sent[-1][1] == "warning"
    r = _post(c, at(10, disk__used_pct=86.0))
    assert r.json()["alerts"] == 0                                           # то же состояние — без повтора
    r = _post(c, at(15, disk__used_pct=20.0))
    assert r.json()["alerts"] == 1 and "снова в порядке" in sent[-1][2]       # восстановление
    r = _post(c, at(20, containers__0__restarts=3))
    assert sent[-1][0] == "Контейнер: mrs" and "перезапускался" in sent[-1][2]


def test_latest_history_and_services_list_untouched(monkeypatch):
    c = _client(monkeypatch, [])
    host = "read-host"
    now = datetime.now(timezone.utc)
    _post(c, {**BASE, "host": host, "collected_at": (now - timedelta(minutes=10)).isoformat()})
    _post(c, {**snap(memory__available_mb=350), "host": host, "collected_at": now.isoformat()})
    import jwt
    admin = jwt.encode({"sub": "a@b.c", "role": "ADMIN", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
                       os.environ["JWT_SECRET"], algorithm="HS512")
    auth = {"Authorization": f"Bearer {admin}"}
    assert c.get(f"/api/monitoring/server-metrics/latest?host={host}").status_code in (401, 403)   # не публично
    lat = c.get(f"/api/monitoring/server-metrics/latest?host={host}", headers=auth).json()
    assert lat["available"] and lat["overall"] == "degraded" and lat["stale"] is False
    assert lat["checks"]["Сервер: память"]["status"] == "degraded"
    hist = c.get(f"/api/monitoring/server-metrics/history?hours=1&host={host}", headers=auth).json()
    assert [p["mem_available_mb"] for p in hist["points"]] == [2400, 350]
    names = [s["name"] for s in c.get("/api/monitoring/services", headers=auth).json()["services"]]
    assert not any(n.startswith(("Сервер:", "Контейнер:", "Копия базы", "Сертификат:", "Ошибки 5xx:")) for n in names)


def test_stale_flag(monkeypatch):
    c = _client(monkeypatch, [])
    host = "stale-host"
    old = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    _post(c, {**BASE, "host": host, "collected_at": old})
    import jwt
    admin = jwt.encode({"sub": "a@b.c", "role": "ADMIN", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
                       os.environ["JWT_SECRET"], algorithm="HS512")
    lat = c.get(f"/api/monitoring/server-metrics/latest?host={host}", headers={"Authorization": f"Bearer {admin}"}).json()
    assert lat["stale"] is True and lat["age_seconds"] >= 19 * 60
