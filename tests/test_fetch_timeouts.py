from __future__ import annotations

import asyncio
import time

import pytest

from app import killchain, main
from app.models import SearchResult


def test_kill_chain_hard_wall_clock_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(killchain, "is_safe_url", lambda url, verbose=False: True)
    monkeypatch.setenv("KILLCHAIN_PER_URL_TIMEOUT", "1.5")

    async def slow_impl(**kwargs):
        await asyncio.sleep(30)
        raise AssertionError("should be cancelled")

    monkeypatch.setattr(killchain, "_kill_chain_impl", slow_impl)

    t0 = time.monotonic()
    result = asyncio.run(killchain.kill_chain(None, "https://slow.example/page"))
    dt = time.monotonic() - t0
    assert dt < 3.0
    assert result.content is None
    assert "timed out" in (result.error or "").lower()


def test_attach_content_partial_results_within_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FETCH_ATTACH_TIMEOUT", "2.0")
    monkeypatch.setattr(main, "http_client", object())
    monkeypatch.setattr(main, "content_cache", None)

    async def fake_kill_chain(client, url, **kwargs):
        if "slow" in url:
            await asyncio.sleep(20)
            raise AssertionError("should be cancelled")
        await asyncio.sleep(0.05)
        return killchain.KillChainResult(
            url=url, content="正文抓取成功内容", strategy="direct", chars=8, cached=False,
            strategies_tried=["direct"],
        )

    monkeypatch.setattr(main, "kill_chain", fake_kill_chain)
    results = [
        SearchResult(title="fast", url="https://fast.example/a", snippet="", engines=["bing"], score=1, position=1),
        SearchResult(title="slow", url="https://slow.example/b", snippet="", engines=["bing"], score=1, position=2),
    ]

    t0 = time.monotonic()
    asyncio.run(main._attach_content(results))
    dt = time.monotonic() - t0
    assert dt < 4.0
    assert results[0].content == "正文抓取成功内容"
    assert results[1].content is None
