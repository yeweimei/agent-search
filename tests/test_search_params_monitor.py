from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main
from app.cache import Cache
from app.database import QueryDatabase
from app.main import EngineDescriptor, EngineSelection
from tests.test_api import FakeResponse, FakeSearxngClient


class FakeBingConfigClient(FakeSearxngClient):
    async def get(self, url: str, params: dict | None = None, timeout: float | None = None, **kwargs):
        if url.endswith("/config"):
            return FakeResponse({"engines": [{"name": "bing", "shortcut": "b", "enabled": True, "categories": ["general"]}]})
        return await super().get(url, params=params, timeout=timeout, **kwargs)


@pytest.fixture
def api_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ADMIN_DB_PATH", str(tmp_path / "data" / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(tmp_path / "data" / "egress.json"))
    monkeypatch.setattr(main, "_AUTH_TOKEN", "tok-search")
    monkeypatch.setattr(main, "cache", Cache(ttl=3600))
    monkeypatch.setattr(main, "http_client", FakeBingConfigClient())
    main._rate_store.clear()
    main._global_timestamps.clear()
    with TestClient(main.app) as client:
        yield client, {"Authorization": "Bearer tok-search"}, monkeypatch


def _fake_sx_resp(results=None):
    return main.SearxngQueryResponse(results=results or [
        {"title": "t1", "url": "https://example.com/1", "content": "snippet", "engines": ["bing"]},
    ], upstream_status="ok")


def test_search_time_range_page_language_forwarding_and_cache(api_env) -> None:
    client, hdr, mp = api_env
    calls = []

    async def fake_q(query, count=10, engines=None, **kw):
        calls.append({"query": query, "count": count, "engines": engines, "kw": kw})
        return _fake_sx_resp()

    mp.setattr(main, "_query_searxng", fake_q)

    r1 = client.get("/search", params={"q": "python release news", "count": 3, "engines": "bing", "time_range": "week", "page": 2, "language": "en-US"}, headers=hdr)
    assert r1.status_code == 200, r1.text
    assert r1.json()["meta"]["page"] == 2 and r1.json()["meta"]["time_range"] == "week"
    assert calls[-1]["kw"].get("time_range") == "week"
    assert calls[-1]["kw"].get("page") == 2
    assert calls[-1]["kw"].get("language") == "en-US"

    # Same params hit cache (no new upstream call)
    before = len(calls)
    r1_again = client.get("/search", params={"q": "python release news", "count": 3, "engines": "bing", "time_range": "week", "page": 2, "language": "en-US"}, headers=hdr)
    assert r1_again.status_code == 200 and r1_again.json()["meta"]["cached"] is True
    assert len(calls) == before

    # Different page does NOT hit page-2 cache
    r2 = client.get("/search", params={"q": "python release news", "count": 3, "engines": "bing", "time_range": "week", "page": 3, "language": "en-US"}, headers=hdr)
    assert r2.status_code == 200 and r2.json()["meta"]["page"] == 3
    assert len(calls) == before + 1 and calls[-1]["kw"].get("page") == 3

    # Omitting language keeps auto (not forced en-US) and doesn't pass language kwarg
    r3 = client.get("/search", params={"q": "English query may mix languages", "count": 3, "engines": "bing"}, headers=hdr)
    assert r3.status_code == 200
    assert "language" not in calls[-1]["kw"]
    assert "time_range" not in calls[-1]["kw"]
    assert "page" not in calls[-1]["kw"]

    # Auto-pool time_range includes time-capable yandex on top of bing (explicit engines= does NOT)
    r_auto_tr = client.get("/search", params={"q": "auto pool week filter check", "count": 3, "time_range": "week"}, headers=hdr)
    assert r_auto_tr.status_code == 200
    eng_arg = calls[-1]["engines"]
    assert eng_arg and "yandex" in eng_arg.split(",")

    # Invalid time_range -> 400
    bad = client.get("/search", params={"q": "abc", "time_range": "decade", "engines": "bing"}, headers=hdr)
    assert bad.status_code == 400

    # Unit check of explicit vs auto augmentation helper
    assert "yandex" not in main._with_time_range_engine("bing", "day", allow_augment=False).split(",")
    assert "yandex" in main._with_time_range_engine("bing", "day", allow_augment=True).split(",")


def test_remote_searxng_sends_pageno_and_optional_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = []

    class FakeResp:
        def raise_for_status(self):
            pass
        def json(self):
            return {"results": [], "unresponsive_engines": []}

    class FakeHttp:
        async def get(self, url, params=None, timeout=None):
            captured.append(params)
            return FakeResp()

    monkeypatch.setattr(main, "http_client", FakeHttp())
    asyncio.run(main._query_searxng_remote("test q", count=5, engines="bing", language="zh-CN", time_range="day", page=4))
    assert captured[-1]["pageno"] == 4 and captured[-1]["time_range"] == "day" and captured[-1]["language"] == "zh-CN"

    asyncio.run(main._query_searxng_remote("test q", count=5, engines="bing"))
    assert captured[-1]["pageno"] == 1
    assert "language" not in captured[-1] and "time_range" not in captured[-1]


@pytest.mark.asyncio
async def test_strategy_mode_forwards_page_and_time_range(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.cache import Cache
    monkeypatch.setattr(main, "cache", Cache(ttl=60))
    monkeypatch.setattr(main, "query_db", QueryDatabase(db_path=":memory:") if False else main.query_db)
    captured = []

    async def fake_resolve(*a, **kw):
        return EngineSelection(value="bing", engines=[EngineDescriptor(name="bing", shortcut="b", categories=["general"])])

    async def fake_q(query, count=10, engines=None, **kw):
        captured.append(kw)
        return _fake_sx_resp()

    async def noop_log(*a, **kw):
        return None

    monkeypatch.setitem(main.SEARCH_STRATEGY_MODES, "general", [pk for pk in main.SEARCH_STRATEGY_MODES["general"] if pk.source == "searxng"])
    monkeypatch.setattr(main, "_resolve_engine_selection", fake_resolve)
    monkeypatch.setattr(main, "_query_searxng", fake_q)
    monkeypatch.setattr(main.query_db, "log_query", noop_log)

    resp = await main._search_strategy_impl(q="news", count=2, mode="general", fetch=False, time_range="month", page=3, language="en-US")
    assert resp.meta.page == 3 and resp.meta.time_range == "month"
    assert any(c.get("time_range") == "month" and c.get("page") == 3 for c in captured), captured


def test_log_query_runs_off_event_loop(tmp_path: Path) -> None:
    db = QueryDatabase(db_path=str(tmp_path / "q.db"))
    seen_threads = []
    orig = db._log_query_sync

    def slow_log(rows):
        seen_threads.append(threading.current_thread().name)
        time.sleep(0.2)
        orig(rows)

    db._log_query_sync = slow_log

    async def run():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.02)

        t = asyncio.create_task(ticker())
        await asyncio.gather(
            db.log_query("q1", ["bing"], 1, 10.0),
            db.log_query("q2", ["bing"], 1, 12.0),
        )
        stop = True
        await t
        return ticks

    ticks = asyncio.run(run())
    # Offloaded to worker thread (not main thread) and both ran concurrently (<0.4s serial)
    assert seen_threads and all(name != threading.current_thread().name for name in seen_threads)
    assert ticks >= 6  # event loop kept running during the 0.2s DB sleeps


def test_admin_monitor_endpoint_and_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ADMIN_DB_PATH", str(tmp_path / "data" / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(tmp_path / "data" / "egress.json"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-pass-123")
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "")
    monkeypatch.setattr(main, "_AUTH_TOKEN", "")
    monkeypatch.setattr(main, "http_client", FakeSearxngClient())
    monkeypatch.setattr(main, "query_db", QueryDatabase(db_path=str(tmp_path / "q.db")))
    main._rate_store.clear()
    main._global_timestamps.clear()

    with TestClient(main.app) as client:
        assert client.get("/web/api/monitor/search").status_code == 401
        r = client.post("/web/api/auth/login", json={"username": "admin", "password": "test-admin-pass-123"})
        assert r.status_code == 200

        # Seed 2 logical queries: first has 2 engine rows (same timestamp), second is slow
        ts = time.time() - 60
        main.query_db._log_query_sync([
            ("first q", ts, "bing", 5, 1200.0),
            ("first q", ts, "baidu-direct", 5, 1200.0),
            ("slow q", ts + 5, "bing", 0, 15000.0),
        ])
        body = client.get("/web/api/monitor/search").json()
        assert body["summary"]["total"] == 2, body["summary"]
        assert body["summary"]["zero_results"] == 1 and body["summary"]["over_10s"] == 1
        assert body["summary"]["max_ms"] == 15000.0
        assert len(body["hourly"]) == 24
        recent = body["recent"][0]
        assert recent["query"] == "slow q"
        first_ev = [x for x in body["recent"] if x["query"] == "first q"][0]
        assert sorted(first_ev["engines"]) == ["baidu-direct", "bing"]
        assert "crawl4ai_status" in body["backends"] and "baidu-direct" in body["custom_engines"]


def test_mcp_search_schemas_include_time_page_language() -> None:
    import asyncio, sys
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
                tools = {t.name: t for t in (await session.list_tools()).tools}
                for name in ("search", "search_strategy"):
                    props = tools[name].input_schema["properties"]
                    assert {"time_range", "page", "language"} <= set(props), props.keys()

    asyncio.run(asyncio.wait_for(run(), timeout=30))
