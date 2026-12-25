"""[25.12.2026 · владелец «старые записи не считать», INFO.md TODO п.22] Наши проверки сайта не считаются посетителями ни в
одной сводке посещаемости: браузер без окна (HeadlessChrome) — никогда; запись без страны — только в окне «сайт с ноутбука
писал в боевую очередь» (OWN_CHECK_NO_COUNTRY_FROM … _TO); до и после окна запись без страны — посетитель (данные до
25.11 приходили без страны все; после 25.12 сайт сам не пишет такие визиты). Данные не удаляются.
Правило до кода: живой посетитель со страной — считается; браузер без окна со страной — нет; без страны внутри окна — нет,
вне окна — да. Офлайн, временная SQLite (tests/conftest.py)."""
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-own-checks")
os.environ.setdefault("MONITORING_INGEST_TOKEN", "test-ingest")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

P = "/t22"   # свой префикс — не смешивается со строками других тестов
CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
HEADLESS = CHROME.replace("Chrome/", "HeadlessChrome/")


def _seed(monkeypatch):
    import main
    from monitoring.database import Base, SessionLocal, engine
    from monitoring.models import WebEvent
    Base.metadata.create_all(bind=engine)
    now = datetime.utcnow()
    monkeypatch.setattr(main, "OWN_CHECK_NO_COUNTRY_FROM", now - timedelta(days=10))
    monkeypatch.setattr(main, "OWN_CHECK_NO_COUNTRY_TO", now - timedelta(days=2))
    rows = [
        ("visitor", CHROME, "IL", now - timedelta(hours=1)),          # считается
        ("headless-live", HEADLESS, "DE", now - timedelta(hours=1)),  # проверка живого сайта — нет
        ("laptop-in-window", CHROME, None, now - timedelta(days=5)),  # сайт с ноутбука — нет
        ("laptop-headless", HEADLESS, None, now - timedelta(days=5)),  # нет
        ("no-country-before", CHROME, None, now - timedelta(days=20)),  # до окна — посетитель
        ("no-country-after", CHROME, None, now - timedelta(days=1)),   # после окна — посетитель
        ("no-ua", None, "FR", now - timedelta(hours=2)),               # без браузера — посетитель (не ломается на NULL)
    ]
    db = SessionLocal()
    try:
        db.query(WebEvent).filter(WebEvent.path.like(f"{P}-%")).delete(synchronize_session=False)
        for name, ua, country, at in rows:
            db.add(WebEvent(event_type="pageview", path=f"{P}-{name}", visitor_id=f"v-{name}", session_id=f"s-{name}",
                            user_agent=ua, country=country, created_at=at))
        db.add(WebEvent(event_type="event", event_name="price_answer", path=f"{P}-event", user_agent=HEADLESS,
                        created_at=now))
        db.commit()
    finally:
        db.close()
    monkeypatch.setenv("MONITORING_READ_TOKEN", "read-22")
    return TestClient(main.app)


COUNTED = {f"{P}-visitor", f"{P}-no-country-before", f"{P}-no-country-after", f"{P}-no-ua"}


def test_pages_list_skips_own_checks(monkeypatch):
    c = _seed(monkeypatch)
    r = c.get("/api/monitoring/analytics/pages", params={"days": 30, "scope": "all"}, headers={"X-Read-Token": "read-22"})
    assert r.status_code == 200, r.text
    mine = {p["path"] for p in r.json()["pages"] if p["path"].startswith(P)}
    assert mine == COUNTED


def test_summary_counts_skip_own_checks(monkeypatch):
    c = _seed(monkeypatch)
    r = c.get("/api/monitoring/analytics", params={"days": 30}, headers={"X-Read-Token": "read-22"})
    assert r.status_code == 200, r.text
    j = r.json()
    top = {p.get("path") or p.get("value") or p.get("key"): p for p in j.get("top_pages") or []}
    for name in ("headless-live", "laptop-in-window", "laptop-headless"):
        assert f"{P}-{name}" not in top
    import main
    from monitoring.database import SessionLocal
    from monitoring.models import WebEvent
    db = SessionLocal()
    try:   # the same condition the summary uses: 4 of our 7 pageviews
        n = db.query(WebEvent).filter(WebEvent.path.like(f"{P}-%"), main._counted_pageview()).count()
    finally:
        db.close()
    assert n == len(COUNTED)
