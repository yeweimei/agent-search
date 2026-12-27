from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import content_cache as cc
from app import database as qdb
from app import main
from app.admin.routes import clear_login_limits
from app.admin.store import get_store
from app.cache import Cache
from tests.test_api import FakeSearxngClient

sys.path.insert(0, str(Path(__file__).parents[1] / "mcp-server"))


def test_content_cache_lock_errors_are_nonfatal(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = cc.ContentCache(str(tmp_path / "cc.db"))

    def locked_conn():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache, "_connect", locked_conn)

    async def run():
        await cache.set("https://example.com/a", "hello", "direct")
        await cache.log_fetch("https://example.com/a", "direct", True, 5, ["direct"], None)
        got = await cache.get("https://example.com/a")
        return got

    assert asyncio.run(run()) is None


def test_query_log_lock_error_does_not_raise(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = qdb.QueryDatabase(str(tmp_path / "q.db"))
    monkeypatch.setattr(db, "_connect", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    asyncio.run(db.log_query("q", ["bing"], 1, 10.0))


def test_mcp_search_engines_takes_precedence_over_mode() -> None:
    pytest.importorskip("mcp")
    from agent_search_mcp.server import _build_search_params

    p = _build_search_params({"query": "小米", "mode": "news", "engines": "bing,baidu-direct", "fetch": True})
    assert p == {"q": "小米", "count": 10, "engines": "bing,baidu-direct", "fetch": "true"}
    assert "mode" not in p

    p2 = _build_search_params({"query": "小米", "mode": "news"}, default_count=5)
    assert p2["mode"] == "news" and p2["count"] == 5


@pytest.fixture
def resilient_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_DB_PATH", str(data_dir / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(data_dir / "egress.json"))
    monkeypatch.setattr(main, "_AUTH_TOKEN", "")
    monkeypatch.setattr(main, "http_client", FakeSearxngClient())
    monkeypatch.setattr(main, "cache", Cache(ttl=3600))
    monkeypatch.setattr(main, "content_cache", None)
    monkeypatch.setattr(main, "query_db", qdb.QueryDatabase(str(data_dir / "query_log.db")))
    clear_login_limits()
    main._rate_store.clear()
    main._global_timestamps.clear()
    store = get_store()
    store.bootstrap(static_token="")
    with TestClient(main.app) as client:
        yield client, store


def test_news_falls_back_when_all_news_engines_disabled(resilient_env) -> None:
    client, store = resilient_env
    store.set_engine_preferences({
        "reuters": False,
        "bing news": False,
        "duckduckgo news": False,
    })
    main.cache.clear()
    response = client.get("/news", params={"q": "2026年12月26日 新闻", "count": 5})
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body["results"], list)


@pytest.mark.asyncio
async def test_strategy_skips_disabled_provider_packs_and_merges_general_pool(
    resilient_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, store = resilient_env
    store.set_engine_preferences({
        "wikipedia": False, "wikidata": False, "hackernews": False,
        "brave": False, "duckduckgo": False,
    })
    store.set_engine_preferences({"bing": True, "yandex": True})
    # Fake catalog contains duckduckgo/brave/github; add bing/yandex into catalog by
    # patching _resolve_engine_selection passthrough for real enabled names via catalog mock.
    from app.main import EngineDescriptor, EngineSelection

    async def fake_catalog():
        disabled = store.disabled_engine_keys()
        catalog = {
            "duckduckgo": EngineDescriptor(name="duckduckgo", shortcut="ddg", categories=["general"]),
            "bing": EngineDescriptor(name="bing", shortcut="b", categories=["general"]),
            "yandex": EngineDescriptor(name="yandex", shortcut="yd", categories=["general"]),
        }
        return {k: v for k, v in catalog.items() if k not in disabled}

    monkeypatch.setattr(main, "_enabled_engine_catalog", fake_catalog)
    store.set_engine_preferences({"duckduckgo": False})

    called_providers: list[str] = []

    class FakeProvider:
        def __init__(self, name):
            self.name = name

        async def search(self, client, q, count, **kwargs):
            called_providers.append(self.name)
            from app.search_providers import ProviderResponse
            return ProviderResponse(results=[], provider=self.name)

    monkeypatch.setattr(main, "provider_by_name", lambda name: FakeProvider(name))
    remote_engines: list[str | None] = []

    async def fake_remote(query, count=10, engines=None, categories=None, timeout=None):
        remote_engines.append(engines)
        from app.main import SearxngQueryResponse
        return SearxngQueryResponse(
            results=[{"title": "t1", "url": "https://example.com/1", "content": "s", "engines": ["bing"]}],
            upstream_status="ok",
        )

    monkeypatch.setattr(main, "_query_searxng_remote", fake_remote)
    main.cache.clear()
    monkeypatch.setenv("DEFAULT_POOL_EXCLUDE", "")
    resp = await main._search_strategy_impl(q="2026 news", count=1, mode="general", fetch=False)
    assert resp.results
    # Disabled providers wikipedia/wikidata/hackernews are skipped.
    assert "wikipedia" not in called_providers and "wikidata" not in called_providers and "hackernews" not in called_providers
    # General searxng pack merged enabled general engines (bing, yandex), not duckduckgo.
    assert remote_engines and "bing" in remote_engines[0] and "yandex" in remote_engines[0]
    assert "duckduckgo" not in remote_engines[0]


@pytest.mark.asyncio
async def test_bare_query_searxng_respects_default_engine_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import EngineDescriptor

    async def fake_catalog():
        return {
            "bing": EngineDescriptor(name="bing", shortcut="b", categories=["general"]),
            "yandex": EngineDescriptor(name="yandex", shortcut="yd", categories=["general"]),
        }

    monkeypatch.setattr(main, "_enabled_engine_catalog", fake_catalog)
    monkeypatch.setattr(main, "_disabled_engine_keys", lambda: {"sogou"})
    captured = []

    async def fake_remote(query, count=10, engines=None, categories=None, timeout=None):
        captured.append(engines)
        return main.SearxngQueryResponse(results=[])

    monkeypatch.setattr(main, "_query_searxng_remote", fake_remote)
    await main._query_searxng("bare call", count=5)
    assert captured[-1] == "bing"
    monkeypatch.setenv("DEFAULT_POOL_EXCLUDE", "")
    await main._query_searxng("bare call 2", count=5)
    assert set(captured[-1].split(",")) == {"bing", "yandex"}
