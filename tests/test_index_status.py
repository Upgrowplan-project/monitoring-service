"""[19.12.2026 · владелец «Г. точная проверка индекса»] GET /api/monitoring/visibility/index-status + gsc_client.inspect_urls.

Правило (до кода): по каждому адресу — ответ Google (verdict PASS = в индексе, coverage — причина) или строка error с кодом;
отказ Google, сеть, нет ключей — никогда не «в индексе»; ошибка не кэшируется, ответ кэшируется на cache_hours; больше 100
адресов или чужой сайт — 400; доступ по паролю на чтение. Офлайн: запросы к Google подменены."""
import os
import sys
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-index-status")
os.environ.setdefault("MONITORING_INGEST_TOKEN", "test-ingest")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from monitoring.visibility import gsc_client as G  # noqa: E402

S = "https://www.upgrowplan.com"
INDEXED = {"inspectionResult": {"indexStatusResult": {
    "verdict": "PASS", "coverageState": "Submitted and indexed", "indexingState": "INDEXING_ALLOWED",
    "robotsTxtState": "ALLOWED", "pageFetchState": "SUCCESSFUL", "lastCrawlTime": "2026-12-10T04:00:00Z",
    "googleCanonical": f"{S}/blog/a", "userCanonical": f"{S}/blog/a"}}}
NOT_INDEXED = {"inspectionResult": {"indexStatusResult": {
    "verdict": "NEUTRAL", "coverageState": "Crawled - currently not indexed", "pageFetchState": "SUCCESSFUL"}}}


def fake_post(answers):
    calls = []

    def post(u):
        calls.append(u)
        a = answers[u]
        if isinstance(a, Exception):
            raise a
        return a
    return post, calls


def test_inspect_rows_and_visible_failures():
    answers = {
        f"{S}/blog/a": (200, INDEXED, ""),
        f"{S}/blog/b": (200, NOT_INDEXED, ""),
        f"{S}/blog/c": (403, {"error": {"message": "User does not have sufficient permission"}}, ""),
        f"{S}/blog/d": (200, {}, ""),
        f"{S}/blog/e": TimeoutError("timed out"),
    }
    post, calls = fake_post(answers)
    rows = {r["url"]: r for r in G.inspect_urls(list(answers), S + "/", "tok", post=post)}
    assert rows[f"{S}/blog/a"]["verdict"] == "PASS" and rows[f"{S}/blog/a"]["coverage"] == "Submitted and indexed"
    assert rows[f"{S}/blog/a"]["last_crawl"] == "2026-12-10T04:00:00Z" and rows[f"{S}/blog/a"]["error"] is None
    assert rows[f"{S}/blog/b"]["verdict"] == "NEUTRAL" and rows[f"{S}/blog/b"]["coverage"] == "Crawled - currently not indexed"
    assert rows[f"{S}/blog/c"]["verdict"] is None and "HTTP 403" in rows[f"{S}/blog/c"]["error"]
    assert "permission" in rows[f"{S}/blog/c"]["error"]
    assert rows[f"{S}/blog/d"]["verdict"] is None and rows[f"{S}/blog/d"]["error"]          # пустой ответ — не «в индексе»
    assert rows[f"{S}/blog/e"]["verdict"] is None and "сеть" in rows[f"{S}/blog/e"]["error"]
    assert len(calls) == 5


def test_no_token_means_error_for_every_url():
    rows = G.inspect_urls([f"{S}/x", f"{S}/y"], S + "/", None, post=lambda u: (200, INDEXED, ""))
    assert all(r["verdict"] is None and r["error"] for r in rows)


def test_endpoint_cache_limits_and_read_token(monkeypatch):
    import main
    main._INDEX_STATUS_CACHE.clear()
    post, calls = fake_post({f"{S}/blog/a": (200, INDEXED, ""), f"{S}/blog/c": (403, {}, "denied")})
    monkeypatch.setattr(G, "access_token", lambda cfg: "tok")
    real = G.inspect_urls
    monkeypatch.setattr(G, "inspect_urls", lambda urls, site, token: real(urls, site, token, post=post))
    monkeypatch.setenv("MONITORING_READ_TOKEN", "read-1912")
    c = TestClient(main.app)
    h = {"X-Read-Token": "read-1912"}

    r = c.get("/api/monitoring/visibility/index-status", params={"urls": f"{S}/blog/a,{S}/blog/c"}, headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["asked"] == 2 and d["indexed"] == 1 and d["errors"] == 1 and d["from_cache"] == 0
    assert d["by_coverage"] == {"Submitted and indexed": 1, "ошибка": 1}
    assert [i["url"] for i in d["items"]] == [f"{S}/blog/a", f"{S}/blog/c"]           # порядок как в запросе

    d2 = c.get("/api/monitoring/visibility/index-status", params={"urls": f"{S}/blog/a,{S}/blog/c"}, headers=h).json()
    assert d2["from_cache"] == 1 and calls.count(f"{S}/blog/a") == 1                   # ответ из кэша
    assert calls.count(f"{S}/blog/c") == 2                                             # ошибку спрашиваем заново

    many = ",".join(f"{S}/p{i}" for i in range(101))
    assert c.get("/api/monitoring/visibility/index-status", params={"urls": many}, headers=h).status_code == 400
    foreign = c.get("/api/monitoring/visibility/index-status", params={"urls": "https://evil.example/x"}, headers=h)
    assert foreign.status_code == 400
    assert c.get("/api/monitoring/visibility/index-status", params={"urls": f"{S}/blog/a"}).status_code in (401, 403)
