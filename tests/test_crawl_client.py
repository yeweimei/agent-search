from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app import crawl_client as cc


def _fake_factory(handler, captured: dict[str, Any]):
    class _Client:
        def __init__(self, **kwargs):
            captured["kwargs"] = kwargs
            captured["headers"] = kwargs.get("headers")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return handler(url, json)

    return _Client


def test_crawl_pages_sandbox_safe_payload_and_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai:11235")
    monkeypatch.setenv("CRAWL4AI_API_TOKEN", "tok-c4")
    monkeypatch.setattr(cc, "is_safe_url", lambda u: True)
    captured: dict[str, Any] = {}

    def handler(url, body):
        params = body["crawler_config"]["params"]
        assert "js_code" not in params and "simulate_user" not in params and "proxy_config" not in params
        assert params["extraction_strategy"]["type"] == "JsonCssExtractionStrategy"
        return httpx.Response(200, json={
            "success": True,
            "results": [{
                "url": "https://example.com/a",
                "redirected_url": "https://example.com/a-final",
                "success": True,
                "status_code": 200,
                "markdown": {"raw_markdown": "# Title\n\nBody text here", "fit_markdown": ""},
                "metadata": {"title": "Title"},
                "extracted_content": '[{"heading": "Title"}]',
                "html": "<html>should never be returned</html>" * 100,
            }],
        })

    recs = asyncio.run(cc.crawl_pages(
        ["https://example.com/a"],
        max_chars=20,
        css_selector="article",
        extraction_schema={"schema": {"name": "T", "baseSelector": "h1", "fields": []}},
        client_factory=_fake_factory(handler, captured),
    ))
    assert captured["kwargs"]["trust_env"] is False
    assert captured["headers"]["Authorization"] == "Bearer tok-c4"
    assert len(recs) == 1
    r = recs[0]
    assert r["success"] is True and r["url"] == "https://example.com/a"
    assert r["fetched_url"] == "https://example.com/a-final"
    assert r["chars"] == 20 and len(r["content"]) == 20
    assert r["extracted_content"] == [{"heading": "Title"}]
    assert "html" not in r


def test_crawl_pages_ssrf_block_and_alignment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai:11235")
    monkeypatch.setattr(cc, "is_safe_url", lambda u: "169.254.169.254" not in u and "127.0.0.1" not in u)
    called = []

    def handler(url, body):
        called.extend(body["urls"])
        return httpx.Response(200, json={
            "success": True,
            "results": [
                {"url": "https://b.example/", "success": True, "markdown": {"raw_markdown": "ok b"}, "metadata": {}},
            ],
        })

    urls = ["http://169.254.169.254/latest/meta-data", "https://a.example/missing", "https://b.example/", "http://127.0.0.1:3939/"]
    recs = asyncio.run(cc.crawl_pages(urls, client_factory=_fake_factory(handler, {})))
    assert called == ["https://a.example/missing", "https://b.example/"]
    assert [r["url"] for r in recs] == urls
    assert recs[0]["success"] is False and "Unsafe" in recs[0]["error"]
    assert recs[1]["success"] is False
    assert recs[2]["success"] is True and recs[2]["content"] == "ok b"
    assert recs[3]["success"] is False


def test_crawl_pages_timeout_returns_failures_not_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai:11235")
    monkeypatch.setattr(cc, "is_safe_url", lambda u: True)

    class _TimeoutClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *a, **kw):
            raise httpx.ReadTimeout("slow")

    recs = asyncio.run(cc.crawl_pages(["https://example.com"], client_factory=_TimeoutClient))
    assert recs[0]["success"] is False and "ReadTimeout" in recs[0]["error"]


def test_crawl_site_bounds_and_deep_strategy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai:11235")
    monkeypatch.setattr(cc, "is_safe_url", lambda u: True)
    captured: dict[str, Any] = {}

    def handler(url, body):
        return httpx.Response(200, json={
            "success": True,
            "server_processing_time_s": 1.23,
            "results": [
                {"url": "https://example.com/", "success": True, "markdown": {"raw_markdown": "root"}, "metadata": {"title": "Home"}, "dispatch_result": {"depth": 0}},
                {"url": "https://example.com/sub", "success": True, "markdown": {"raw_markdown": "sub"}, "metadata": {"title": "Sub"}, "dispatch_result": {"depth": 1}},
            ],
        })

    out = asyncio.run(cc.crawl_site(
        "https://example.com/",
        max_depth=99, max_pages=999, strategy="dfs",
        client_factory=_fake_factory(handler, captured),
    ))
    assert out["success"] is True and out["pages_crawled"] == 2 and out["pages_succeeded"] == 2
    ds = captured["json"]["crawler_config"]["params"]["deep_crawl_strategy"]
    assert ds["type"] == "DFSDeepCrawlStrategy"
    assert ds["params"]["max_depth"] == 3 and ds["params"]["max_pages"] == 30
    assert out["results"][1]["depth"] == 1 and out["results"][1]["content"] == "sub"


def test_crawl_site_surfaces_crawl4ai_policy_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai:11235")
    monkeypatch.setattr(cc, "is_safe_url", lambda u: True)

    def handler(url, body):
        return httpx.Response(400, text="Rejected config: field 'deep_crawl_strategy' is not permitted")

    out = asyncio.run(cc.crawl_site("https://example.com/", client_factory=_fake_factory(handler, {})))
    assert out["success"] is False and "HTTP 400" in out["error"]


def test_real_is_safe_url_blocks_loopback() -> None:
    from app.killchain import is_safe_url
    assert is_safe_url("http://127.0.0.1:3939/") is False
    assert is_safe_url("file:///etc/passwd") is False
