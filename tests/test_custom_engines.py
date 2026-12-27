from __future__ import annotations

import json
import pytest
from fastapi.testclient import TestClient

from app import custom_engines as ce
from app import main
from app.browser_service import SearchRequest
from app.browser_search import (
    extract_search_results,
    result_url,
    search_challenge,
    search_navigation_allowed,
    search_url,
)
from app.admin.routes import clear_login_limits
from app.admin.store import get_store
from app.cache import Cache
from tests.test_api import FakeSearxngClient


BAIDU_FIXTURE = """
<html><head><title>小米汽车_百度搜索</title></head><body>
<div class="result c-container" mu="https://www.xiaomiev.com/">
  <h3 class="t"><a href="http://www.baidu.com/link?url=abc">小米汽车</a></h3>
  <p>小米汽车官方网站介绍</p>
</div>
<div class="result c-container" mu="https://baike.baidu.com/item/test/1">
  <h3><a href="http://www.baidu.com/link?url=def">小米汽车-百度百科</a></h3>
  <span>百科词条内容</span>
</div>
<div class="result c-container" mu="https://www.xiaomiev.com/">
  <h3><a href="http://www.baidu.com/link?url=abc">小米汽车重复</a></h3>
</div>
<div class="result c-container" mu="https://image.baidu.com/search/index?tn=baiduimage">
  <h3><a href="#">百度图片</a></h3>
</div>
</body></html>
"""


SHENMA_FIXTURE = """
<html><head><title>广西 人工智能 政策-神马搜索</title></head><body>
<div class="qk-card"><div class="qk-title"><div class="qk-title-content">
  <a class="qk-link-wrapper" href="https://www.gxzf.gov.cn/a.html"><div class="qk-title-text"><em>广西</em>人工智能三年行动方案</div></a>
</div></div>
<div class="summary-section"><a class="qk-link-wrapper" href="https://www.gxzf.gov.cn/a.html"><div class="qk-paragraph">高水平建设<em>广西人工智能</em>实验室</div></a></div></div>
<div class="qk-card"><div class="qk-title"><div class="qk-title-content">
  <a class="qk-link-wrapper" href="https://m.sm.cn/s?q=other"><div class="qk-title-text">其他人还搜了</div></a>
</div></div></div>
<div class="qk-card"><div class="qk-title"><div class="qk-title-content">
  <a class="qk-link-wrapper" href="https://www.gxzf.gov.cn/a.html"><div class="qk-title-text">重复结果</div></a>
</div></div></div>
<div class="qk-card"><div class="qk-title"><div class="qk-title-content">
  <a class="qk-link-wrapper" href="http://bbstxq.liuzhou.gov.cn/wsbs/1.shtml"><div class="qk-title-text">柳州 <em>人工智能</em> 政策</div></a>
</div></div><div class="qk-paragraph">柳州推进人工智能产业</div></div>
<div class="qk-card"><div class="qk-title"><div class="qk-title-content"><div class="qk-title-text">无链接卡片</div></div></div></div>
</body></html>
"""


def test_shenma_parse_html_extracts_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    rows = ce.parse_shenma_html(SHENMA_FIXTURE, limit=10)
    assert [r["url"] for r in rows] == [
        "https://www.gxzf.gov.cn/a.html",
        "http://bbstxq.liuzhou.gov.cn/wsbs/1.shtml",
    ]
    assert rows[0]["title"] == "广西人工智能三年行动方案"
    assert rows[0]["content"] == "高水平建设广西人工智能实验室"
    assert rows[0]["engines"] == ["shenma-direct"]
    assert rows[1]["title"] == "柳州 人工智能 政策"


def _tt_block(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return (
        'window.T && (T.qf || T.flow) && (T.qf || T.flow).call(T,{ data: '
        + payload
        + ', src_id: "67-default", index: 0, impression_id: "x" });'
    )


def _toutiao_fixture() -> str:
    zlink = (
        "https://article.zlink.toutiao.com/J4dQM?alert=0&article.zlink=1"
        "&h5_url=http%3A%2F%2Fwww.gxzf.gov.cn%2Fa.shtml"
    )
    blocks = [
        _tt_block({
            "cell_type": 67,
            "display": {
                "title": {"text": "<em>广西</em>人工智能三年行动方案", "marked": "<em>广西</em>人工智能三年行动方案"},
                "summary": {"text": "高水平建设<em>广西人工智能</em>实验室"},
                "info": {"url": zlink},
            },
        }),
        _tt_block({
            "cell_type": 67,
            "title": "南宁<em>人工智能</em>政策",
            "url": "https://www.nanning.gov.cn/b.html",
            "summary": "南宁人工智能政策摘要",
        }),
        _tt_block({
            "cell_type": 67,
            "display": {"title": {"text": "重复结果"}, "info": {"url": zlink}},
        }),
        _tt_block({"cell_type": 21, "title": "", "display": {}}),
        _tt_block({
            "cell_type": 67,
            "display": {"title": {"text": "无链接"}, "summary": {"text": "缺 url"}},
        }),
    ]
    return '<html><head><title>广西 人工智能 政策-头条搜索</title></head><body>' + "".join(blocks) + "</body></html>"


def test_toutiao_parse_html_unwraps_zlink_and_dedupes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    rows = ce.parse_toutiao_html(_toutiao_fixture(), limit=10)
    assert [r["url"] for r in rows] == [
        "http://www.gxzf.gov.cn/a.shtml",
        "https://www.nanning.gov.cn/b.html",
    ]
    assert rows[0]["title"] == "广西人工智能三年行动方案"
    assert rows[0]["content"] == "高水平建设广西人工智能实验室"
    assert rows[0]["engines"] == ["toutiao-direct"]
    assert rows[1]["title"] == "南宁人工智能政策"


def test_toutiao_client_rate_limits_uses_offset_and_reuses_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    clock = _FakeClock()
    fixture = _toutiao_fixture()
    sessions: list[_FakeSession] = []

    def factory() -> _FakeSession:
        s = _FakeSession([fixture, fixture])
        sessions.append(s)
        return s

    client = ce.ToutiaoDirectClient(
        session_factory=factory, min_interval=2.0, clock=clock, sleep=clock.sleep
    )
    import asyncio

    r1 = asyncio.run(client.search("广西 人工智能 政策", 5))
    r2 = asyncio.run(client.search("广西 人工智能 政策", 5, page=2))
    assert len(r1) == 2 and len(r2) == 2
    assert len(sessions) == 1
    calls = sessions[0].calls
    assert len(calls) == 2
    assert calls[0][1].get("keyword") == "广西 人工智能 政策"
    assert calls[0][1].get("pd") == "synthesis"
    assert calls[1][1].get("offset") == "10"
    assert clock.sleeps and max(clock.sleeps) >= 1.0


def test_toutiao_client_captcha_retry_then_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    captcha_html = '<html><head><title>安全验证</title></head><body>verify</body></html>'
    fixture = _toutiao_fixture()
    sessions = [
        _FakeSession([captcha_html]),
        _FakeSession([captcha_html]),
        _FakeSession([fixture]),
    ]

    def factory() -> _FakeSession:
        return sessions.pop(0) if sessions else _FakeSession([fixture])

    client = ce.ToutiaoDirectClient(
        session_factory=factory,
        min_interval=1.0,
        cooldown_seconds=600.0,
        clock=clock,
        sleep=clock.sleep,
    )
    import asyncio

    with pytest.raises(ce.ToutiaoCooldownError):
        asyncio.run(client.search("广西 人工智能 政策", 5))
    assert len(sessions) == 1

    with pytest.raises(ce.ToutiaoCooldownError):
        asyncio.run(client.search("广西 人工智能 政策", 5))
    assert len(sessions) == 1

    clock.now += 700.0
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    rows = asyncio.run(client.search("广西 人工智能 政策", 5))
    assert rows and len(sessions) == 0


def test_baidu_parse_html_extracts_real_mu_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    rows = ce.parse_baidu_html(BAIDU_FIXTURE, limit=10)
    assert [r["url"] for r in rows] == [
        "https://www.xiaomiev.com/",
        "https://baike.baidu.com/item/test/1",
    ]
    assert rows[0]["title"] == "小米汽车"
    assert rows[0]["engines"] == ["baidu-direct"]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 4))
        self.now += seconds


class _FakeResp:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text


class _FakeSession:
    def __init__(self, search_texts: list[str]) -> None:
        self.cookies: dict[str, str] = {}
        self._texts = list(search_texts)
        self.calls: list[tuple] = []
        self.closed = False

    def get(self, url: str, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/"):
            self.cookies["BAIDUID"] = "fake-id"
            return _FakeResp(200, "<title>百度一下</title>")
        text = self._texts.pop(0) if self._texts else BAIDU_FIXTURE
        return _FakeResp(200, text)

    def close(self) -> None:
        self.closed = True


def test_baidu_client_rate_limits_and_warms_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    clock = _FakeClock()
    sessions: list[_FakeSession] = []

    def factory() -> _FakeSession:
        s = _FakeSession([BAIDU_FIXTURE, BAIDU_FIXTURE])
        sessions.append(s)
        return s

    client = ce.BaiduDirectClient(
        session_factory=factory, min_interval=4.0, clock=clock, sleep=clock.sleep
    )
    import asyncio

    r1 = asyncio.run(client.search("小米汽车", 5))
    r2 = asyncio.run(client.search("华为", 5))
    assert len(r1) == 2 and len(r2) == 2
    assert len(sessions) == 1, "session should be reused after warmup"
    search_calls = [c for c in sessions[0].calls if not c[0].endswith("/")]
    assert len(search_calls) == 2
    # At least min_interval elapsed between outbound request start times.
    assert clock.sleeps and max(clock.sleeps) >= 3.0


def test_baidu_client_captcha_retry_then_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    captcha_html = '<html><head><title>安全验证码-独立验证</title></head><body>verify</body></html>'
    sessions = [
        _FakeSession([captcha_html]),
        _FakeSession([captcha_html]),
        _FakeSession([BAIDU_FIXTURE]),
    ]

    def factory() -> _FakeSession:
        return sessions.pop(0) if sessions else _FakeSession([BAIDU_FIXTURE])

    client = ce.BaiduDirectClient(
        session_factory=factory,
        min_interval=1.0,
        cooldown_seconds=600.0,
        clock=clock,
        sleep=clock.sleep,
    )
    import asyncio

    with pytest.raises(ce.BaiduCooldownError):
        asyncio.run(client.search("小米汽车", 5))
    # All three prepared sessions consumed? No: first two sessions used (warmup + captcha each).
    assert len(sessions) == 1, "two failed sessions consumed before entering cooldown"

    # While in cooldown, no new sessions are created and no HTTP calls happen.
    with pytest.raises(ce.BaiduCooldownError):
        asyncio.run(client.search("小米汽车", 5))
    assert len(sessions) == 1

    # Advance beyond cooldown and ensure recovery with a fresh session.
    clock.now += 700.0
    rows = asyncio.run(client.search("小米汽车", 5))
    assert rows and len(sessions) == 0


def test_shenma_client_rate_limits_and_reuses_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    clock = _FakeClock()
    sessions: list[_FakeSession] = []

    def factory() -> _FakeSession:
        s = _FakeSession([SHENMA_FIXTURE, SHENMA_FIXTURE])
        sessions.append(s)
        return s

    client = ce.ShenmaDirectClient(
        session_factory=factory, min_interval=2.0, clock=clock, sleep=clock.sleep
    )
    import asyncio

    r1 = asyncio.run(client.search("广西 人工智能 政策", 5))
    r2 = asyncio.run(client.search("广西 人工智能 政策", 5, page=2))
    assert len(r1) == 2 and len(r2) == 2
    assert len(sessions) == 1, "session should be reused between searches"
    assert len(sessions[0].calls) == 2
    assert sessions[0].calls[1][1].get("page") == "2"
    assert clock.sleeps and max(clock.sleeps) >= 1.0


def test_shenma_client_captcha_retry_then_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    captcha_html = '<html><head><title>安全验证</title></head><body>verify</body></html>'
    sessions = [
        _FakeSession([captcha_html]),
        _FakeSession([captcha_html]),
        _FakeSession([SHENMA_FIXTURE]),
    ]

    def factory() -> _FakeSession:
        return sessions.pop(0) if sessions else _FakeSession([SHENMA_FIXTURE])

    client = ce.ShenmaDirectClient(
        session_factory=factory,
        min_interval=1.0,
        cooldown_seconds=600.0,
        clock=clock,
        sleep=clock.sleep,
    )
    import asyncio

    with pytest.raises(ce.ShenmaCooldownError):
        asyncio.run(client.search("广西 人工智能 政策", 5))
    assert len(sessions) == 1, "two failed sessions consumed before entering cooldown"

    with pytest.raises(ce.ShenmaCooldownError):
        asyncio.run(client.search("广西 人工智能 政策", 5))
    assert len(sessions) == 1

    clock.now += 700.0
    monkeypatch.setattr(ce, "is_safe_url", lambda url: True)
    rows = asyncio.run(client.search("广西 人工智能 政策", 5))
    assert rows and len(sessions) == 0


def test_quark_navigation_and_extraction_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.browser_search.is_safe_url", lambda url: True)

    assert search_url("quark", "小米汽车") == "https://www.quark.cn/s?q=%E5%B0%8F%E7%B1%B3%E6%B1%BD%E8%BD%A6"
    assert search_navigation_allowed("https://www.quark.cn/s?q=x", "quark") is True
    assert search_navigation_allowed("https://www.quark.cn/s/HRX222nPTuo2DKigV5?q=x", "quark") is True
    assert search_navigation_allowed("https://www.quark.cn/ai?q=x", "quark") is False
    assert search_navigation_allowed("https://evil.quark.cn/s/AbC", "quark") is False
    assert search_navigation_allowed("https://example.com/s/AbC", "quark") is False
    assert search_navigation_allowed("http://www.quark.cn/s/AbC", "quark") is False

    assert result_url("https://www.quark.cn/picture?q=x", "quark") is None
    assert result_url("https://quark.sm.cn/s?q=x", "quark") is None
    assert result_url("https://www.xiaomiev.com/", "quark") == "https://www.xiaomiev.com/"

    html = """
    <section class="sc" data-sc='{"ads":1}'>
      <div class="qk-title-content"><a href="https://ad.example.com/p">广告结果</a></div>
    </section>
    <section class="sc" data-sc='{"ads":0}'>
      <div class="qk-title-content"><a href="https://www.xiaomiev.com/">小米汽车<em>官网</em></a></div>
      <p>小米汽车官方介绍摘要</p>
      <div class="qk-source-content"><a href="https://www.xiaomiev.com/">小米汽车官网</a></div>
    </section>
    <section class="sc">
      <div class="qk-title"><div class="qk-title-content"><a href="https://www.xiaomiev.com/">重复链接</a></div></div>
    </section>
    <section class="sc">
      <div class="qk-title-content"><a href="https://www.quark.cn/internal">内部跳转</a></div>
    </section>
    """
    rows = extract_search_results(html, "quark", 10)
    assert len(rows) == 1
    assert rows[0]["url"] == "https://www.xiaomiev.com/"
    assert "小米汽车" in rows[0]["title"]
    assert rows[0]["content"] == "小米汽车官方介绍摘要"
    assert rows[0]["engines"] == ["quark"]

    assert search_challenge("安全验证码", "安全验证", "<html></html>", provider="quark") is True
    assert search_challenge("小米汽车 - 夸克AI", "正常正文", "<html></html>", provider="quark") is False
    assert SearchRequest(provider="quark", query="测试").provider == "quark"


@pytest.fixture
def custom_api_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    from pathlib import Path

    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_DB_PATH", str(data_dir / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(data_dir / "egress.json"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "correct horse battery staple")
    monkeypatch.setenv("ADMIN_SESSION_TTL_SECONDS", "3600")
    monkeypatch.setattr(main, "_AUTH_TOKEN", "")
    monkeypatch.setattr(main, "http_client", FakeSearxngClient())
    monkeypatch.setattr(main, "cache", Cache(ttl=3600))
    monkeypatch.setattr(main, "content_cache", None)
    clear_login_limits()
    main._rate_store.clear()
    main._global_timestamps.clear()
    store = get_store()
    store.bootstrap(static_token="")
    with TestClient(main.app) as client:
        yield client, store


def test_custom_engines_registered_and_toggleable_in_admin(custom_api_env) -> None:
    client, _ = custom_api_env
    pub = client.get("/engines")
    assert pub.status_code == 200
    pub_names = {e["name"]: e["enabled"] for e in pub.json()}
    assert pub_names.get("baidu-direct") is True
    assert pub_names.get("shenma-direct") is True
    assert pub_names.get("toutiao-direct") is True
    assert pub_names.get("quark") is True

    login = client.post(
        "/web/api/auth/login",
        json={"username": "admin", "password": "correct horse battery staple"},
    )
    csrf = login.json()["csrf_token"]
    headers = {"X-CSRF-Token": csrf}

    listing = client.get("/web/api/engines").json()
    bd = next(e for e in listing["engines"] if e["name"] == "baidu-direct")
    assert bd["configurable"] is True and bd["agentsearch_enabled"] is True

    upd = client.put(
        "/web/api/engines", json={"engines": {"baidu-direct": False}}, headers=headers
    )
    assert upd.status_code == 200, upd.text
    # Both canonical name and shortcut resolve to the disabled engine.
    assert client.get("/search", params={"q": "x", "engines": "baidu-direct"}).status_code == 400
    assert client.get("/search", params={"q": "x", "engines": "bd"}).status_code == 400

    reenable = client.put(
        "/web/api/engines", json={"engines": {"baidu-direct": True}}, headers=headers
    )
    assert reenable.status_code == 200, reenable.text

    # shenma-direct is registered and resolves by its "sm" shortcut too.
    sm_update = client.put(
        "/web/api/engines", json={"engines": {"shenma-direct": False}}, headers=headers
    )
    assert sm_update.status_code == 200, sm_update.text
    assert client.get("/search", params={"q": "x", "engines": "sm"}).status_code == 400
    sm_reenable = client.put(
        "/web/api/engines", json={"engines": {"shenma-direct": True}}, headers=headers
    )
    assert sm_reenable.status_code == 200, sm_reenable.text

    # toutiao-direct resolves by its "td" shortcut too.
    td_update = client.put(
        "/web/api/engines", json={"engines": {"toutiao-direct": False}}, headers=headers
    )
    assert td_update.status_code == 200, td_update.text
    assert client.get("/search", params={"q": "x", "engines": "td"}).status_code == 400
    td_reenable = client.put(
        "/web/api/engines", json={"engines": {"toutiao-direct": True}}, headers=headers
    )
    assert td_reenable.status_code == 200, td_reenable.text


@pytest.mark.asyncio
async def test_query_searxng_custom_only_and_mixed_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "http_client", FakeSearxngClient())
    monkeypatch.setattr(main, "_disabled_engine_keys", lambda: set())

    remote_calls: list[dict] = []
    original_remote = main._query_searxng_remote

    async def recording_remote(query, count=10, engines=None, categories=None, timeout=None):
        remote_calls.append({"engines": engines, "query": query})
        return await original_remote(query, count=count, engines=engines, categories=categories, timeout=timeout)

    monkeypatch.setattr(main, "_query_searxng_remote", recording_remote)

    async def fake_custom(name: str, query: str, count: int = 10):
        return ce.CustomEngineResult(results=[{
            "title": f"{name} hit for {query}",
            "url": f"https://custom.example/{name}",
            "content": "custom snippet",
            "engines": [name],
        }])

    monkeypatch.setattr(main, "query_custom_engine", fake_custom)

    # Custom-only: never calls SearXNG.
    res = await main._query_searxng("test", count=5, engines="baidu-direct")
    assert res.results and res.results[0]["url"] == "https://custom.example/baidu-direct"
    assert res.upstream_status == "ok"
    assert remote_calls == []

    # Mixed: only SearXNG engines forwarded to remote SearXNG.
    res2 = await main._query_searxng(
        "test", count=5, engines="brave,baidu-direct,shenma-direct,toutiao-direct,quark"
    )
    assert len(remote_calls) == 1
    assert remote_calls[0]["engines"] == "brave"
    urls = {r["url"] for r in res2.results}
    assert "https://custom.example/baidu-direct" in urls and "https://custom.example/shenma-direct" in urls
    assert "https://custom.example/toutiao-direct" in urls and "https://custom.example/quark" in urls

    # Default (no engines) never adds custom names.
    res3 = await main._query_searxng("test", count=5)
    assert res3 is not None and "baidu-direct" not in str(remote_calls[-1]["engines"])
    assert all("baidu-direct" not in str(c) and "quark" not in str(c) for c in remote_calls)


@pytest.mark.asyncio
async def test_query_searxng_custom_error_reported_in_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_custom(name: str, query: str, count: int = 10):
        return ce.CustomEngineResult(error="cooling down after CAPTCHA")

    monkeypatch.setattr(main, "query_custom_engine", failing_custom)
    res = await main._query_searxng("test", count=5, engines="quark")
    assert res.results == []
    assert res.upstream_status == "error"
    assert "quark" in res.unresponsive_engines
    assert any("quark" in err for err in res.upstream_errors)
