"""[26.12.2026 · владелец «роботов надо учитывать отдельно»] Сборщик под видом людей не считается посетителем и виден
отдельным числом (disguised_robots). Правило до кода (с записей с ноября, main.ROBOT_BURST_*): в одном часе и одном часовом
поясе ≥ 8 посетителей с одним просмотром за всё время, без перехода и метки, ≥ 80% — разные страницы.
Робот: 10 разных страниц за час с одним поясом. Посетители: 7 таких же (меньше порога); 10 человек на ОДНУ страницу (толпа
с поста); 10 разных страниц без часового пояса; запись без visitor_id в часе робота; посетитель с двумя просмотрами.
Свои часовые пояса «Test/…» — строки других тестов в общей SQLite в группы не попадают."""
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-robots")
os.environ.setdefault("MONITORING_INGEST_TOKEN", "test-ingest")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

P = "/trb"
CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
TZ_ROBOT, TZ_SMALL, TZ_POST = "Test/Robots", "Test/Small", "Test/Post"
H = {"X-Read-Token": "read-rb"}


def _seed(monkeypatch):
    import main
    from monitoring.database import Base, SessionLocal, engine
    from monitoring.models import WebEvent
    Base.metadata.create_all(bind=engine)
    hour = (datetime.utcnow() - timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
    rows = []  # (visitor, path, tz, at, referrer)
    rows += [(f"rb-{i}", f"{P}-robot-{i}", TZ_ROBOT, hour + timedelta(minutes=2 + i), None) for i in range(10)]
    rows += [(f"sm-{i}", f"{P}-small-{i}", TZ_SMALL, hour + timedelta(minutes=2 + i), None) for i in range(7)]
    rows += [(f"po-{i}", f"{P}-post", TZ_POST, hour + timedelta(minutes=2 + i), None) for i in range(10)]
    rows += [(f"nt-{i}", f"{P}-notz-{i}", None, hour + timedelta(minutes=2 + i), None) for i in range(10)]
    rows += [(None, f"{P}-noid", TZ_ROBOT, hour + timedelta(minutes=30), None)]
    rows += [("tw", f"{P}-twice-a", TZ_ROBOT, hour + timedelta(minutes=31), None),
             ("tw", f"{P}-twice-b", TZ_ROBOT, hour + timedelta(minutes=33), None)]
    db = SessionLocal()
    try:
        db.query(WebEvent).filter(WebEvent.path.like(f"{P}-%")).delete(synchronize_session=False)
        for vid, path, tz, at, ref in rows:
            db.add(WebEvent(event_type="pageview", path=path, visitor_id=vid, session_id=f"s-{vid}", user_agent=CHROME,
                            country="US", timezone=tz, referrer=ref, created_at=at))
        db.commit()
    finally:
        db.close()
    monkeypatch.setenv("MONITORING_READ_TOKEN", "read-rb")
    return TestClient(main.app), hour


def _mine(c):
    r = c.get("/api/monitoring/analytics/pages", params={"days": 30, "scope": "all"}, headers=H)
    assert r.status_code == 200, r.text
    return {p["path"]: p["views"] for p in r.json()["pages"] if p["path"].startswith(P)}


def test_robot_burst_not_a_visitor_people_kept(monkeypatch):
    c, _ = _seed(monkeypatch)
    mine = _mine(c)
    assert not any(p.startswith(f"{P}-robot-") for p in mine), mine          # робот не посетитель
    assert sum(v for p, v in mine.items() if p.startswith(f"{P}-small-")) == 7  # меньше порога — посетители
    assert mine.get(f"{P}-post") == 10                                         # толпа с поста — люди
    assert sum(v for p, v in mine.items() if p.startswith(f"{P}-notz-")) == 10  # без пояса — посетители
    assert mine.get(f"{P}-noid") == 1                                          # без visitor_id — не теряется
    assert mine.get(f"{P}-twice-a") == 1 and mine.get(f"{P}-twice-b") == 1      # два просмотра — человек


def test_robots_shown_separately(monkeypatch):
    c, hour = _seed(monkeypatch)
    r = c.get("/api/monitoring/analytics", params={"days": 30}, headers=H)
    assert r.status_code == 200, r.text
    bursts = [b for b in r.json()["disguised_robots"]["bursts"] if b["timezone"].startswith("Test/")]
    assert bursts == [{"hour": hour.isoformat(), "timezone": TZ_ROBOT, "visitors": 10, "pages": 10}], bursts
    r7 = c.get("/api/monitoring/analytics", params={"days": 2}, headers=H)   # наплыв 3 дня назад — вне 2 дней
    assert not [b for b in r7.json()["disguised_robots"]["bursts"] if b["timezone"].startswith("Test/")]
