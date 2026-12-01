"""[01.12 · INFO.md п.21] Полный список страниц /api/monitoring/analytics/pages: больше 10 страниц (прежний top_pages режет до 10);
адрес с меткой (?utm_source) сливается со своей страницей; уникальные посетители — по visitor_id; служебные страницы — только в
scope=all; section=blog оставляет только статьи EN и RU; просмотр старше периода не считается; числа совпадают с top_pages.
Офлайн, временная SQLite (tests/conftest.py)."""
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-analytics-pages")
os.environ.setdefault("MONITORING_INGEST_TOKEN", "test-ingest")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

P = "/t21"   # свой префикс — не смешивается со строками других тестов


def _seed():
    import main
    from monitoring.database import Base, engine
    Base.metadata.create_all(bind=engine)
    c = TestClient(main.app)
    now = datetime.utcnow()
    pv = []
    for i in range(12):                                          # 12 страниц, у i-й — i+1 просмотр
        for k in range(i + 1):
            pv.append({"path": f"{P}-page-{i:02d}", "visitor_id": f"v{k % 2}"})
    pv += [
        {"path": f"/blog{P}-art", "url": f"https://www.upgrowplan.com/blog{P}-art?utm_source=linkedin", "visitor_id": "a"},
        {"path": f"/blog{P}-art?utm_source=linkedin", "visitor_id": "b"},
        {"path": f"/ru/blog{P}-art", "visitor_id": "a"},
        {"path": f"/account{P}", "visitor_id": "a"},
        {"path": f"{P}-old", "visitor_id": "a", "created_at": (now - timedelta(days=40)).isoformat() + "Z"},
    ]
    r = c.post("/api/monitoring/events-batch", json={"pageviews": pv},
               headers={"X-Ingest-Token": os.environ["MONITORING_INGEST_TOKEN"]})
    assert r.status_code == 200, r.text
    from monitoring.database import SessionLocal                  # старая строка, записанная до очистки при приёме
    from monitoring.models import WebEvent
    db = SessionLocal()
    try:
        db.add(WebEvent(event_type="pageview", path=f"/blog{P}-art?utm_source=x&token=secret", visitor_id="c",
                        created_at=now))
        db.commit()
    finally:
        db.close()
    return c


def _get(c, monkeypatch, **params):
    monkeypatch.setenv("MONITORING_READ_TOKEN", "read-21")
    r = c.get("/api/monitoring/analytics/pages", params=params, headers={"X-Read-Token": "read-21"})
    assert r.status_code == 200, r.text
    return r.json()


def test_all_pages_not_cut_to_ten(monkeypatch):
    c = _seed()
    j = _get(c, monkeypatch)
    mine = [p for p in j["pages"] if P in p["path"]]
    by_path = {p["path"]: p for p in mine}
    assert sum(1 for p in mine if p["path"].startswith(f"{P}-page-")) == 12
    assert by_path[f"{P}-page-00"]["views"] == 1 and by_path[f"{P}-page-11"]["views"] == 12
    assert by_path[f"{P}-page-11"]["visitors"] == 2
    art = by_path[f"/blog{P}-art"]                                # метка ?utm_source не делит страницу на две
    assert (art["views"], art["visitors"], art["lang"]) == (3, 3, "en")
    assert not any("?" in p["path"] for p in j["pages"])            # строка запроса не попадает в ответ
    ru = by_path[f"/ru/blog{P}-art"]
    assert (ru["page"], ru["lang"]) == (f"/blog{P}-art", "ru")    # page без /ru — складывать EN и RU
    assert f"/account{P}" not in by_path                          # служебная — не публичная
    assert f"{P}-old" not in by_path                              # 40 дней назад — вне 30 дней
    views = [p["views"] for p in j["pages"]]
    assert views == sorted(views, reverse=True)
    assert j["pages_count"] == len(j["pages"]) and j["pageviews"] == sum(views)


def test_scope_all_section_blog_and_longer_period(monkeypatch):
    c = _seed()
    paths = {p["path"] for p in _get(c, monkeypatch, scope="all")["pages"]}
    assert f"/account{P}" in paths
    blog = _get(c, monkeypatch, section="blog")["pages"]
    assert {p["path"] for p in blog if P in p["path"]} == {f"/blog{P}-art", f"/ru/blog{P}-art"}
    assert all(p["page"].startswith("/blog") for p in blog)
    assert f"{P}-old" in {p["path"] for p in _get(c, monkeypatch, days=60)["pages"]}
    monkeypatch.setenv("MONITORING_READ_TOKEN", "read-21")
    bad = c.get("/api/monitoring/analytics/pages", params={"scope": "x"}, headers={"X-Read-Token": "read-21"})
    assert bad.status_code == 400


def test_counts_match_existing_top_pages(monkeypatch):
    c = _seed()
    full = {p["path"]: p["views"] for p in _get(c, monkeypatch)["pages"]}
    an = c.get("/api/monitoring/analytics", headers={"X-Read-Token": "read-21"}).json()
    top = an["marketing"]["top_pages"]
    assert len(top) == 10                                         # прежний ответ не менялся
    assert all(full[t["key"]] == t["count"] for t in top)        # одни и те же числа
    assert an["marketing"]["totals"]["pageviews"] >= sum(full.values())
