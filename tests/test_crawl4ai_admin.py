from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app import main
from app.admin import crawl4ai as c4
from app.admin.routes import clear_login_limits
from app.admin.store import get_store
from app.cache import Cache
from app.egress_config import load_egress_config
from tests.test_api import FakeSearxngClient

SAMPLE_YML = """
app:
  host: 0.0.0.0
  port: 11235
security:
  enabled: true
  api_token: keep-this-secret-field-untouched
  headers:
    x_frame_options: DENY
limits:
  max_pages: 100
  wall_clock_s: 300
rate_limiting:
  enabled: true
  default_limit: 1000/minute
crawler:
  rate_limiter:
    base_delay: [1.0, 2.0]
  pool:
    max_pages: 40
llm:
  provider: openai/gpt-test
"""


@pytest.fixture
def c4_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data_dir = tmp_path / "data"
    c4_dir = tmp_path / "c4cfg"
    c4_dir.mkdir()
    (c4_dir / "config.yml").write_text(SAMPLE_YML, encoding="utf-8")

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_DB_PATH", str(data_dir / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(data_dir / "egress.json"))
    monkeypatch.setenv("CRAWL4AI_CONFIG_DIR", str(c4_dir))
    monkeypatch.setenv("CRAWL4AI_API_TOKEN", "upstream-secret-token")
    monkeypatch.setenv("CRAWL4AI_BASE_URL", "http://crawl4ai-mock:11235")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "correct horse battery staple")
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
        login = client.post(
            "/web/api/auth/login",
            json={"username": "admin", "password": "correct horse battery staple"},
        )
        assert login.status_code == 200, login.text
        csrf = login.json()["csrf_token"]
        yield client, csrf, c4_dir, store


def test_c4_requires_auth(c4_env) -> None:
    client, csrf, _, _ = c4_env
    client.cookies.clear()
    assert client.get("/web/api/crawl4ai/config").status_code == 401
    assert client.get("/web/crawl4ai/page/playground").status_code == 401


def test_c4_config_whitelist_inode_and_restore(c4_env) -> None:
    client, csrf, c4_dir, _ = c4_env
    p = c4_dir / "config.yml"
    before_ino = os.stat(p).st_ino

    got = client.get("/web/api/crawl4ai/config")
    assert got.status_code == 200, got.text
    assert got.json()["settings"]["limits.max_pages"] == 100

    # CSRF enforced
    assert client.put("/web/api/crawl4ai/config", json={"settings": {"limits.max_pages": 50}}).status_code == 403

    headers = {"X-CSRF-Token": csrf}
    upd = client.put(
        "/web/api/crawl4ai/config",
        headers=headers,
        json={"settings": {
            "limits.max_pages": 60,
            "crawler.rate_limiter.base_delay_min": 0.5,
            "crawler.rate_limiter.base_delay_max": 3.5,
            "rate_limiting.default_limit": "500/minute",
        }},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["settings"]["limits.max_pages"] == 60
    assert os.stat(p).st_ino == before_ino, "must preserve bind-mounted inode"

    on_disk = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert on_disk["security"]["api_token"] == "keep-this-secret-field-untouched"
    assert on_disk["app"]["port"] == 11235
    assert on_disk["crawler"]["rate_limiter"]["base_delay"] == [0.5, 3.5]
    assert (c4_dir / "config.yml.bak").exists() and (c4_dir / "config.yml.initial").exists()

    # Non-whitelisted security key rejected.
    bad = client.put("/web/api/crawl4ai/config", headers=headers, json={"settings": {"security.api_token": "x"}})
    assert bad.status_code == 400
    # min > max rejected.
    bad2 = client.put("/web/api/crawl4ai/config", headers=headers, json={"settings": {
        "crawler.rate_limiter.base_delay_min": 5.0, "crawler.rate_limiter.base_delay_max": 1.0,
    }})
    assert bad2.status_code == 400

    # Restore last backup (100) then initial.
    r1 = client.post("/web/api/crawl4ai/config/restore", headers=headers, json={"target": "bak"})
    assert r1.status_code == 200 and r1.json()["settings"]["limits.max_pages"] == 100
    r2 = client.post("/web/api/crawl4ai/config/restore", headers=headers, json={"target": "initial"})
    assert r2.status_code == 200 and r2.json()["settings"]["limits.max_pages"] == 100


def test_c4_ui_page_and_upstream_proxy(c4_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, csrf, _, _ = c4_env
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, str(req.url), req.headers.get("authorization"), req.content))
        path = req.url.path
        if path in {"/playground/", "/dashboard/"}:
            return httpx.Response(200, text=f'<html><head><title>UI {path}</title></head><body><a href="/dashboard">dash</a><a href="/playground">pg</a><img src="/static/assets/logo.png"></body></html>')
        if path == "/crawl":
            return httpx.Response(200, json=[{"success": True, "markdown": "OK-BODY"}])
        if path.startswith("/static/"):
            return httpx.Response(200, content=b"PNG-BYTES", headers={"Content-Type": "image/png", "X-Frame-Options": "DENY"})
        return httpx.Response(200, json={"ok": True})

    def factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return httpx.AsyncClient(**kwargs)

    monkeypatch.setattr(c4, "_http_client", factory)

    page = client.get("/web/crawl4ai/page/playground")
    assert page.status_code == 200, page.text
    assert page.headers.get("x-frame-options") == "SAMEORIGIN"
    assert "agentsearch-admin-managed" in page.text and csrf in page.text
    assert 'href="/web/crawl4ai/page/dashboard"' in page.text
    assert 'src="/web/api/crawl4ai/upstream/static/assets/logo.png"' in page.text

    # GET static allowed without CSRF header; Bearer token injected.
    logo = client.get("/web/api/crawl4ai/upstream/static/assets/logo.png")
    assert logo.status_code == 200 and logo.content == b"PNG-BYTES"
    assert logo.headers.get("x-frame-options") is None
    assert seen[-1][2] == "Bearer upstream-secret-token"

    # POST requires CSRF and replaces any client Authorization header.
    bad_csrf = client.post("/web/api/crawl4ai/upstream/crawl", json={"urls": ["https://example.com"]})
    assert bad_csrf.status_code == 403
    ok = client.post(
        "/web/api/crawl4ai/upstream/crawl",
        headers={"X-CSRF-Token": csrf, "Authorization": "Bearer wrong-token"},
        json={"urls": ["https://example.com"]},
    )
    assert ok.status_code == 200 and ok.json()[0]["markdown"] == "OK-BODY"
    assert seen[-1][2] == "Bearer upstream-secret-token"

    # Disallowed prefix / traversal blocked.
    assert client.get("/web/api/crawl4ai/upstream/secret-admin").status_code == 403
    assert client.get("/web/api/crawl4ai/upstream/../server").status_code in {400, 403, 404}


def test_proxy_crawl_channel_default_and_toggle(c4_env) -> None:
    client, csrf, _, store = c4_env
    headers = {"X-CSRF-Token": csrf}
    r = client.put("/web/api/proxy", headers=headers, json={"channels": {"crawl": False}})
    assert r.status_code == 200, r.text
    assert r.json()["channels"]["crawl"] is False
    assert r.json()["channels"]["search"] is True
    on_disk = load_egress_config(store.egress_path)
    assert on_disk["channels"]["crawl"] is False


def test_public_compose_crawl4ai_integration_contract() -> None:
    compose_path = Path(__file__).parents[1] / "docker-compose.yml"
    cfg = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = cfg["services"]

    assert "EGRESS_CRAWL_PORT=8893" in services["egress-proxy"]["environment"]
    assert "./crawl4ai-config:/config-c4:rw" in services["api"]["volumes"]
    assert "./crawl4ai-config/config.yml:/app/config.yml:rw" in services["crawl4ai"]["volumes"]
    assert "CRAWL4AI_API_TOKEN=${CRAWL4AI_API_TOKEN:-}" in services["api"]["environment"]
    assert "http://172.30.0.40:8893" in services["crawl4ai"]["environment"]["CRAWL4AI_UPSTREAM_PROXY"]
    assert services["crawl4ai"]["networks"]["agent-search"]["ipv4_address"] == "172.30.0.45"


def test_ws_bridge_relays_and_auth(c4_env, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.websockets import WebSocketDisconnect
    client, csrf, _, _ = c4_env

    class FakeUpstream:
        def __init__(self):
            self.sent = []
            self.closed = False
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            self.closed = True
        async def send(self, data):
            self.sent.append(data)
        async def recv(self):
            import asyncio
            if self.sent:
                return "UP:" + str(self.sent.pop(0))
            await asyncio.sleep(0.05)
            return "PUSH-TICK"
        async def close(self):
            self.closed = True

    fake = FakeUpstream()
    monkeypatch.setattr(c4, "_ws_connect", lambda uri, token="": fake)

    # Unauthenticated rejected with 4401
    saved_cookies = dict(client.cookies)
    client.cookies.clear()
    try:
        with client.websocket_connect("/web/crawl4ai/ws") as ws:
            ws.receive()
        raise AssertionError("expected disconnect")
    except WebSocketDisconnect as exc:
        assert exc.code == 4401
    for k, v in saved_cookies.items():
        client.cookies.set(k, v)

    # Authenticated client gets pushed message through bridge
    with client.websocket_connect("/web/crawl4ai/ws") as ws:
        ws.send_text("hello")
        got = ws.receive_text()
        assert got in {"UP:hello", "PUSH-TICK"}
    assert fake.closed

    # Shim contains /web/crawl4ai/ws rewrite
    shim = c4._shim_script("csrf-test")
    assert "/web/crawl4ai/ws" in shim
