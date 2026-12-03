"""[03.12 · владелец: посты LinkedIn с меткой на каждый пост] /api/monitoring/analytics → campaigns: визиты по паре
utm_source + utm_campaign. Один пост — одна строка (просмотры, посетители, сессии, страницы входа без строки запроса);
разные источники с одной кампанией не склеиваются; без кампании и старше периода — не попадают; переходы из нейросетей
(utm_source=chatgpt.com) — не кампании. Прежние поля ответа не меняются. Офлайн, временная SQLite (tests/conftest.py)."""
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-analytics-campaigns")
os.environ.setdefault("MONITORING_INGEST_TOKEN", "test-ingest")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

P = "t03c"   # свой префикс кампаний и страниц — не смешивается со строками других тестов


def _seed():
    import main
    from monitoring.database import Base, engine
    Base.metadata.create_all(bind=engine)
    c = TestClient(main.app)
    old = (datetime.utcnow() - timedelta(days=40)).isoformat() + "Z"
    li = {"utm_source": "linkedin", "utm_medium": "social"}
    pv = [
        {"path": f"/blog/{P}-a", **li, "utm_campaign": f"{P}-001", "visitor_id": "v1", "session_id": "s1"},
        {"path": f"/blog/{P}-a?utm_source=linkedin&utm_campaign={P}-001", **li, "utm_campaign": f"{P}-001",
         "visitor_id": "v2", "session_id": "s2"},
        {"path": f"/ai-business-plan-generator", **li, "utm_campaign": f"{P}-001", "visitor_id": "v1", "session_id": "s1"},
        {"path": f"/blog/{P}-b", **li, "utm_campaign": f"{P}-002", "visitor_id": "v3", "session_id": "s3"},
        {"path": f"/blog/{P}-b", "utm_source": "telegram", "utm_campaign": f"{P}-002", "visitor_id": "v4", "session_id": "s4"},
        {"path": f"/blog/{P}-a", **li, "visitor_id": "v5", "session_id": "s5"},                      # без кампании
        {"path": f"/blog/{P}-a", **li, "utm_campaign": f"{P}-old", "visitor_id": "v6", "created_at": old},
        {"path": f"/blog/{P}-a", "utm_source": "chatgpt.com", "utm_campaign": f"{P}-ai", "visitor_id": "v7"},
    ]
    r = c.post("/api/monitoring/events-batch", json={"pageviews": pv},
               headers={"X-Ingest-Token": os.environ["MONITORING_INGEST_TOKEN"]})
    assert r.status_code == 200, r.text
    return c


def _analytics(c, monkeypatch, **params):
    monkeypatch.setenv("MONITORING_READ_TOKEN", "read-03c")
    r = c.get("/api/monitoring/analytics", params=params, headers={"X-Read-Token": "read-03c"})
    assert r.status_code == 200, r.text
    return r.json()


def test_one_row_per_post_with_pages(monkeypatch):
    j = _analytics(_seed(), monkeypatch)
    mine = {(x["source"], x["campaign"]): x for x in j["campaigns"] if x["campaign"].startswith(P)}
    a = mine[("linkedin", f"{P}-001")]
    assert (a["pageviews"], a["visitors"], a["sessions"]) == (3, 2, 2)
    assert a["pages"] == [{"path": f"/blog/{P}-a", "views": 2}, {"path": "/ai-business-plan-generator", "views": 1}]
    assert a["first_seen"] and a["last_seen"]
    assert mine[("linkedin", f"{P}-002")]["pageviews"] == 1           # источники одной кампании не склеиваются
    assert mine[("telegram", f"{P}-002")]["pageviews"] == 1
    assert set(mine) == {("linkedin", f"{P}-001"), ("linkedin", f"{P}-002"), ("telegram", f"{P}-002")}  # нет old/ai


def test_longer_period_and_old_fields_kept(monkeypatch):
    c = _seed()
    keys = {(x["source"], x["campaign"]) for x in _analytics(c, monkeypatch, days=60)["campaigns"]}
    assert ("linkedin", f"{P}-old") in keys                            # 40 дней назад — виден за 60 дней
    j = _analytics(c, monkeypatch)
    for field in ("totals", "timeseries", "top_pages", "top_sources", "top_referrers", "marketing", "funnel"):
        assert field in j
    assert any(s["key"] == "linkedin" for s in j["top_sources"])      # общий счёт по источнику остаётся
