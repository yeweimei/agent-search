from __future__ import annotations

import asyncio

import httpx
import pytest

from app import rerank as rr
from app.models import SearchResult


def _results(n: int) -> list[SearchResult]:
    return [
        SearchResult(
            title=f"标题{i}", url=f"https://example.com/{i}", snippet=f"摘要{i}",
            engines=["bing"], score=0.5, position=i + 1,
        )
        for i in range(n)
    ]


def _fake_client_factory(handler):
    class _Client:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            return handler(url, json, headers)

    return _Client


def test_rerank_standard_v1_response_format(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_BASE_URL", "http://nuc12.local:7000")
    monkeypatch.setenv("RERANK_MODEL", "my-reranker")
    monkeypatch.setenv("RERANK_API_KEY", "secret-key")
    calls = []

    def handler(url, payload, headers):
        calls.append((url, payload, headers))
        assert url == "http://nuc12.local:7000/v1/rerank"
        assert payload["model"] == "my-reranker"
        assert headers["Authorization"] == "Bearer secret-key"
        return httpx.Response(200, json={"results": [
            {"index": 1, "relevance_score": 0.95},
            {"index": 0, "relevance_score": 0.40},
        ]})

    out = asyncio.run(rr.rerank_texts("query", ["doc0", "doc1"], top_n=2, client_factory=_fake_client_factory(handler)))
    assert out == [(1, 0.95), (0, 0.4)]


def test_rerank_legacy_list_response_and_fallback_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_BASE_URL", "http://nuc12.local:7000")
    monkeypatch.delenv("RERANK_API_KEY", raising=False)
    monkeypatch.delenv("RERANK_MODEL", raising=False)
    seen_urls = []

    def handler(url, payload, headers):
        seen_urls.append(url)
        assert "model" not in payload
        if url.endswith("/v1/rerank"):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json=[
            {"index": 2, "relevance_score": 0.9},
            {"index": 0, "relevance_score": 0.5},
        ])

    out = asyncio.run(rr.rerank_texts("q", ["a", "b", "c"], top_n=2, client_factory=_fake_client_factory(handler)))
    assert seen_urls == ["http://nuc12.local:7000/v1/rerank", "http://nuc12.local:7000/rerank"]
    assert out == [(2, 0.9), (0, 0.5)]


def test_rerank_failure_and_timeout_return_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_BASE_URL", "http://nuc12.local:7000")
    monkeypatch.setenv("RERANK_TIMEOUT", "0.5")

    def failing(url, payload, headers):
        raise httpx.ConnectError("connection refused")

    assert asyncio.run(rr.rerank_texts("q", ["a", "b"], client_factory=_fake_client_factory(failing))) is None

    monkeypatch.delenv("RERANK_BASE_URL")
    assert asyncio.run(rr.rerank_texts("q", ["a", "b"])) is None


@pytest.mark.asyncio
async def test_apply_rerank_reorders_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_BASE_URL", "http://nuc12.local:7000")
    monkeypatch.setenv("RERANK_RECALL_SIZE", "20")

    async def fake_scores(query, docs, **kwargs):
        # Reverse pool order
        return [(len(docs) - 1 - i, float(len(docs) - i)) for i in range(min(3, len(docs)))]

    monkeypatch.setattr(rr, "rerank_texts", fake_scores)
    items = _results(6)
    out, applied, ms = await rr.apply_rerank("q", items, 3, request_enabled=True)
    assert applied is True
    assert [x.url for x in out] == ["https://example.com/5", "https://example.com/4", "https://example.com/3"]
    assert [x.position for x in out] == [1, 2, 3]

    async def failed_scores(query, docs, **kwargs):
        return None

    monkeypatch.setattr(rr, "rerank_texts", failed_scores)
    out2, applied2, _ = await rr.apply_rerank("q", items, 3, request_enabled=True)
    assert applied2 is False and out2[0].url == "https://example.com/0"


def test_mcp_params_rerank_serialization() -> None:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parents[1] / "mcp-server"))
    from agent_search_mcp.server import _build_search_params

    assert _build_search_params({"query": "q", "rerank": True})["rerank"] == "true"
    assert _build_search_params({"query": "q", "rerank": False})["rerank"] == "false"
    assert "rerank" not in _build_search_params({"query": "q"})
