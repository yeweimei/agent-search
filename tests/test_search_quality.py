from __future__ import annotations

import pytest

from app import main
from app.dedup import deduplicate_with_scoring
from app.main import EngineDescriptor


@pytest.mark.asyncio
async def test_english_default_pool_verticals_by_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "_disabled_engine_keys", lambda: {"sogou"})

    async def fake_catalog():
        return {
            "bing": EngineDescriptor(name="bing", shortcut="b", categories=["general", "web"]),
            "naver": EngineDescriptor(name="naver", shortcut="nvr", categories=["general", "web"]),
            "stackoverflow": EngineDescriptor(name="stackoverflow", shortcut="so", categories=["it", "q&a"]),
            "arxiv": EngineDescriptor(name="arxiv", shortcut="ax", categories=["science"]),
            "yandex": EngineDescriptor(name="yandex", shortcut="yd", categories=["general"]),
        }

    monkeypatch.setattr(main, "_enabled_engine_catalog", fake_catalog)

    general = await main._default_search_engine_selection(query="OpenAI latest model release")
    assert general is not None
    assert general.value.split(",") == ["bing", "naver"]

    tech = await main._default_search_engine_selection(query="Python asyncio tutorial")
    assert tech is not None
    assert tech.value.split(",") == ["bing", "naver", "stackoverflow"]

    academic = await main._default_search_engine_selection(query="retrieval augmented generation paper")
    assert academic is not None
    assert academic.value.split(",") == ["bing", "naver", "arxiv"]

    # Domain-filtered queries must not pull in vertical engines (site: support).
    scoped = await main._default_search_engine_selection(query="Python asyncio tutorial", domain="docs.python.org")
    assert scoped is not None
    assert scoped.value.split(",") == ["bing", "naver"]


@pytest.mark.asyncio
async def test_language_aware_default_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "_disabled_engine_keys", lambda: {"sogou"})

    async def fake_catalog():
        return {
            "baidu-direct": EngineDescriptor(name="baidu-direct", shortcut="bd", categories=["general"]),
            "shenma-direct": EngineDescriptor(name="shenma-direct", shortcut="sm", categories=["general"]),
            "toutiao-direct": EngineDescriptor(name="toutiao-direct", shortcut="td", categories=["general"]),
            "bing": EngineDescriptor(name="bing", shortcut="b", categories=["general", "web"]),
            "yandex": EngineDescriptor(name="yandex", shortcut="yd", categories=["general"]),
            "quark": EngineDescriptor(name="quark", shortcut="qk", categories=["general"]),
        }

    monkeypatch.setattr(main, "_enabled_engine_catalog", fake_catalog)

    zh = await main._default_search_engine_selection(query="小米汽车 最新消息")
    assert zh is not None
    assert zh.value.split(",") == ["baidu-direct", "shenma-direct", "toutiao-direct", "bing"]

    # Default auto pool excludes yandex (direct-connection timeouts); explicit-only & still enabled.
    en = await main._default_search_engine_selection(query="OpenClaw github")
    assert en is not None
    assert "bing" in en.value and "yandex" not in en.value and "baidu-direct" not in en.value and "shenma-direct" not in en.value and "toutiao-direct" not in en.value and "quark" not in en.value

    # Operator can restore yandex into default pool via env.
    monkeypatch.setenv("DEFAULT_POOL_EXCLUDE", "")
    en2 = await main._default_search_engine_selection(query="OpenClaw github")
    assert en2 is not None and set(en2.value.split(",")) == {"bing", "yandex"}


def test_cjk_bigram_scoring_surfaces_relevant_results_over_token_noise() -> None:
    raw = [
        {"title": "12（自然数之一）_百度百科", "url": "https://baike.baidu.com/item/12", "content": "自然数12", "engines": ["bing"]},
        {"title": "十二（汉语中表示数字12的词语）", "url": "https://baike.baidu.com/item/12w", "content": "词语解释", "engines": ["bing"]},
        {"title": "12月26日晚间央视新闻联播要闻集锦", "url": "https://finance.eastmoney.com/a/news.html", "content": "今日《新闻联播》速览要闻", "engines": ["baidu-direct"]},
        {"title": "视频丨今日《新闻联播》速览〔2026.12.26〕", "url": "https://baijiahao.baidu.com/s?id=1", "content": "12月26日新闻联播内容", "engines": ["baidu-direct"]},
    ]
    ranked = deduplicate_with_scoring(raw, query="12月26日 新闻联播 要闻 2026 央视")
    assert ranked[0].url in {"https://finance.eastmoney.com/a/news.html", "https://baijiahao.baidu.com/s?id=1"}
    # Both relevant news items outrank the single-number dictionary hits.
    top2_urls = {r.url for r in ranked[:2]}
    assert "https://baike.baidu.com/item/12" not in top2_urls


def test_position_score_uses_per_engine_rank_not_global_concatenation() -> None:
    raw = []
    for i in range(12):
        raw.append({"title": f"E1-{i}", "url": f"https://e1.example/{i}", "content": "unrelated", "engines": ["e1"]})
    for i in range(3):
        raw.append({"title": f"E2-{i}", "url": f"https://e2.example/{i}", "content": "unrelated", "engines": ["e2"]})

    ranked = deduplicate_with_scoring(raw)
    by_url = {r.url: r for r in ranked}
    # Top hit from the second engine should get same position component as top hit from first.
    e1_top = by_url["https://e1.example/0"]
    e2_top = by_url["https://e2.example/0"]
    assert e1_top.score == e2_top.score
