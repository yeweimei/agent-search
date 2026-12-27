from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main
from app.cache import Cache
from app.egress_config import DEFAULT_CONFIG
from tests.test_api import FakeSearxngClient


@pytest.fixture
def crawl_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_DB_PATH", str(data_dir / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(data_dir / "egress.json"))
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai-mock:11235")
    monkeypatch.setenv("CRAWL4AI_API_TOKEN", "tok")
    monkeypatch.setattr(main, "_AUTH_TOKEN", "bearer-test-token")
    monkeypatch.setattr(main, "http_client", FakeSearxngClient())
    monkeypatch.setattr(main, "cache", Cache(ttl=3600))
    monkeypatch.setattr(main, "content_cache", None)
    main._rate_store.clear()
    main._global_timestamps.clear()
    with TestClient(main.app) as client:
        yield client, {"Authorization": "Bearer bearer-test-token"}, monkeypatch


def _kill_result(success: bool, chars: int, strategy: str = "direct"):
    class _R:
        pass
    r = _R()
    r.url = "https://example.com/page"
    r.fetched_url = "https://example.com/page"
    r.derived_from = None
    r.content = "x" * chars if chars else None
    r.strategy = strategy if success else "none"
    r.chars = chars
    r.cached = False
    r.strategies_tried = [strategy]
    r.error = None if success else "blocked"
    r.success = success
    r.trust = None
    r.requested_trust = None
    return r


def test_read_requires_token_and_crawl4ai_mode(crawl_env) -> None:
    client, hdr, mp = crawl_env
    assert client.get("/read", params={"url": "https://example.com"}).status_code == 401

    async def fake_crawl_pages(urls, **kw):
        return [{
            "url": urls[0], "fetched_url": "", "title": "T", "content": "crawled content",
            "chars": 14, "success": True, "status_code": 200, "error": None, "extracted_content": None,
        }]

    async def forbidden_kill(*a, **kw):
        raise AssertionError("kill_chain should not run for engine=crawl4ai")

    mp.setattr(main, "crawl_pages", fake_crawl_pages)
    mp.setattr(main, "kill_chain", forbidden_kill)
    r = client.get("/read", params={"url": "https://example.com", "engine": "crawl4ai"}, headers=hdr)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True and body["strategy"] == "crawl4ai" and body["content"] == "crawled content"


def test_read_auto_fallback_only_on_thin_or_failed(crawl_env) -> None:
    client, hdr, mp = crawl_env

    async def fake_crawl_pages(urls, **kw):
        return [{
            "url": urls[0], "fetched_url": "", "title": None, "content": "fallback body content",
            "chars": 21, "success": True, "status_code": 200, "error": None, "extracted_content": None,
        }]

    mp.setattr(main, "crawl_pages", fake_crawl_pages)

    # 1. Successful rich kill chain result -> no fallback
    async def good_kill(*a, **kw):
        return _kill_result(True, 500)
    mp.setattr(main, "kill_chain", good_kill)
    b1 = client.get("/read", params={"url": "https://example.com/page", "engine": "auto"}, headers=hdr).json()
    assert b1["strategy"] == "direct" and b1["success"] is True

    # 2. Failed kill chain -> fallback
    async def bad_kill(*a, **kw):
        return _kill_result(False, 0)
    mp.setattr(main, "kill_chain", bad_kill)
    b2 = client.get("/read", params={"url": "https://example.com/page", "engine": "auto"}, headers=hdr).json()
    assert b2["success"] is True and b2["strategy"] == "crawl4ai-fallback"
    assert "crawl4ai-fallback" in b2["strategies_tried"]

    # 3. engine=fast never falls back even on failure
    b3 = client.get("/read", params={"url": "https://example.com/page", "engine": "fast"}, headers=hdr).json()
    assert b3["success"] is False


def test_read_batch_crawl4ai_engine_and_auto_merge(crawl_env) -> None:
    client, hdr, mp = crawl_env

    async def fake_batch(*a, **kw):
        return [_kill_result(True, 400), _kill_result(False, 0), _kill_result(True, 500)]

    async def fake_crawl_pages(urls, **kw):
        assert urls == ["https://b.example/"]
        return [{
            "url": urls[0], "fetched_url": "", "title": None, "content": "rescued",
            "chars": 7, "success": True, "status_code": 200, "error": None, "extracted_content": None,
        }]

    mp.setattr(main, "kill_chain_batch", fake_batch)
    mp.setattr(main, "crawl_pages", fake_crawl_pages)
    r = client.post("/read/batch", json={"urls": ["https://a.example/", "https://b.example/", "https://c.example/"], "engine": "auto"}, headers=hdr)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 3 and body["successful"] == 3
    assert body["results"][0]["strategy"] == "direct"
    assert body["results"][1]["strategy"] == "crawl4ai-fallback" and body["results"][1]["content"] == "rescued"
    assert body["results"][2]["strategy"] == "direct"


def test_crawl_site_endpoint_and_proxy_status_and_health(crawl_env) -> None:
    client, hdr, mp = crawl_env

    async def fake_crawl_site(url, **kw):
        return {"success": True, "url": url, "pages_crawled": 1, "pages_succeeded": 1, "results": [{"url": url, "content": "hi"}]}

    async def fake_check_c4(force=False):
        return {"available": True, "status": "ok", "version": "0.9.6"}

    mp.setattr(main, "crawl_site", fake_crawl_site)
    mp.setattr(main, "check_crawl4ai", fake_check_c4)
    mp.setattr(main, "is_safe_url", lambda u: u.startswith("https://"))

    # Unauthenticated access rejected
    assert client.post("/crawl/site", json={"url": "https://example.com"}).status_code == 401
    assert client.get("/proxy/status").status_code == 401

    r = client.post("/crawl/site", json={"url": "https://example.com", "max_depth": 2, "max_pages": 5}, headers=hdr)
    assert r.status_code == 200 and r.json()["success"] is True

    bad = client.post("/crawl/site", json={"url": "http://10.0.0.1"}, headers=hdr)
    assert bad.status_code == 400

    ps = client.get("/proxy/status", headers=hdr).json()
    assert ps["proxy"]["enabled"] is False and "password" not in ps["proxy"]
    assert ps["crawl4ai_configured"] is True

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["crawl4ai_available"] is True and h.json()["crawl4ai_status"] == "ok"


def test_mcp_server_exposes_18_tools_with_new_params() -> None:
    import asyncio
    import sys
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    repo_mcp = str(Path(__file__).resolve().parents[1] / "mcp-server")

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_search_mcp"],
            env={"AGENT_SEARCH_URL": "http://127.0.0.1:3939", "AGENT_SEARCH_TOKEN": "t", "PYTHONPATH": repo_mcp},
            cwd=repo_mcp,
        )
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                names = {t.name for t in tools}
                assert len(tools) == 18
                assert {"crawl_site", "proxy_status"} <= names
                ru = next(t for t in tools if t.name == "read_url")
                rb = next(t for t in tools if t.name == "read_batch")
                assert "engine" in ru.input_schema["properties"] and "engine" in rb.input_schema["properties"]
                cs = next(t for t in tools if t.name == "crawl_site")
                assert "max_depth" in cs.input_schema["properties"] and "extraction_schema" in cs.input_schema["properties"]

    asyncio.run(asyncio.wait_for(run(), timeout=30))
