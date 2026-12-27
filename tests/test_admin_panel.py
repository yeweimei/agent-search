from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.admin.routes import clear_login_limits
from app.admin.store import get_store
from app.cache import Cache
from app.egress_config import load_egress_config
from tests.test_api import FakeSearxngClient


@pytest.fixture
def admin_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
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


def _login(client: TestClient) -> str:
    response = client.post(
        "/web/api/auth/login",
        json={"username": "admin", "password": "correct horse battery staple"},
    )
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def test_admin_page_and_index_are_served_without_api_token(admin_env) -> None:
    client, _ = admin_env
    response = client.get("/web")
    assert response.status_code == 200
    assert "AgentSearch" in response.text
    assert response.headers.get("cache-control") == "no-cache"
    asset_path = re.search(r"/web/assets/app\.js\?v=\d+", response.text)
    assert asset_path, "index must reference a versioned app.js URL"
    asset = client.get(asset_path.group(0))
    assert asset.status_code == 200
    assert asset.headers.get("cache-control") == "no-cache"
    style_path = re.search(r"/web/assets/style\.css\?v=\d+", response.text)
    assert style_path, "index must reference a versioned style.css URL"
    assert client.get("/web/assets/app.js").status_code == 200
    assert "/web/assets/vendor/bootstrap.min.css" in response.text
    assert "/web/assets/vendor/bootstrap.bundle.min.js" in response.text
    vendor_css = client.get("/web/assets/vendor/bootstrap.min.css")
    vendor_js = client.get("/web/assets/vendor/bootstrap.bundle.min.js")
    assert vendor_css.status_code == 200 and vendor_css.headers.get("cache-control") == "no-cache"
    assert vendor_js.status_code == 200 and vendor_js.headers.get("cache-control") == "no-cache"


def test_admin_login_session_and_logout(admin_env) -> None:
    client, _ = admin_env
    bad = client.post("/web/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    csrf = _login(client)
    session = client.get("/web/api/auth/session")
    assert session.status_code == 200
    assert session.json()["authenticated"] is True
    assert session.json()["csrf_token"] == csrf
    assert client.get("/web/api/overview").status_code == 200

    logout = client.post("/web/api/auth/logout")
    assert logout.status_code == 403  # CSRF is required
    logout = client.post("/web/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert logout.status_code == 200
    assert client.get("/web/api/overview").status_code == 401


def test_multi_token_management_enable_disable_rotate_and_delete(admin_env) -> None:
    client, _ = admin_env
    csrf = _login(client)
    headers = {"X-CSRF-Token": csrf}

    # Creating requires CSRF.
    assert client.post("/web/api/tokens", json={"name": "agent-a"}).status_code == 403

    created = client.post("/web/api/tokens", json={"name": "agent-a"}, headers=headers)
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["token"].startswith("as_")
    assert first["token_prefix"] and first["token_prefix"] != first["token"]
    assert first["token"].startswith(first["token_prefix"])
    token = first["token"]
    token_id = first["id"]

    listing = client.get("/web/api/tokens").json()
    assert listing["stats"]["enabled"] == 1
    assert all("token_hash" not in row for row in listing["tokens"])
    assert all("token" not in row for row in listing["tokens"])

    # API auth is now required and the new token works.
    assert client.get("/search", params={"q": "python"}).status_code == 401
    ok = client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200, ok.text

    # Disable takes effect immediately.
    disabled = client.patch(f"/web/api/tokens/{token_id}", json={"enabled": False}, headers=headers)
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {token}"}).status_code == 401

    # Re-enable and create a second independent token.
    client.patch(f"/web/api/tokens/{token_id}", json={"enabled": True}, headers=headers)
    second_resp = client.post("/web/api/tokens", json={"name": "agent-b"}, headers=headers)
    second = second_resp.json()
    assert second["token"] != token
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {second['token']}"}).status_code == 200

    # Rotation returns a new token and immediately invalidates the old one.
    rotated = client.post(f"/web/api/tokens/{token_id}/rotate", headers=headers)
    assert rotated.status_code == 200, rotated.text
    rotated_token = rotated.json()["token"]
    assert rotated_token != token
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {rotated_token}"}).status_code == 200

    # Delete revokes immediately.
    assert client.delete(f"/web/api/tokens/{second['id']}", headers=headers).status_code == 200
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": f"Bearer {second['token']}"}).status_code == 401


def test_legacy_env_token_is_seeded_and_can_be_disabled(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, store = admin_env
    monkeypatch.setattr(main, "_AUTH_TOKEN", "legacy-secret")
    legacy = store.ensure_legacy_token("legacy-secret")
    assert legacy is not None

    assert client.get("/search", params={"q": "python"}).status_code == 401
    ok = client.get("/search", params={"q": "python"}, headers={"Authorization": "Bearer legacy-secret"})
    assert ok.status_code == 200, ok.text

    legacy_id = legacy["id"]
    store.set_token_enabled(legacy_id, False)
    # Static env token must not silently bypass the disabled database record.
    assert client.get("/search", params={"q": "python"}, headers={"Authorization": "Bearer legacy-secret"}).status_code == 401


def test_admin_proxy_config_never_returns_password(admin_env) -> None:
    client, store = admin_env
    csrf = _login(client)
    headers = {"X-CSRF-Token": csrf}

    initial = client.get("/web/api/proxy")
    assert initial.status_code == 200
    assert initial.json()["enabled"] is False

    saved = client.put(
        "/web/api/proxy",
        headers=headers,
        json={
            "enabled": True,
            "proxy_url": "http://192.168.3.232:7897",
            "username": "clash-user",
            "password": "proxy-password-value",
            "no_proxy": "localhost,127.0.0.1",
            "channels": {"search": True, "api": False, "browser": True, "crawl": False},
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["enabled"] is True
    assert body["password_set"] is True
    assert "password" not in body
    assert body["channels"] == {"search": True, "api": False, "browser": True, "crawl": False}

    raw = load_egress_config(store.egress_path)
    assert raw["password"] == "proxy-password-value"

    # Omitting password preserves it.
    saved2 = client.put("/web/api/proxy", headers=headers, json={"username": "clash-user-2"})
    assert saved2.status_code == 200
    raw2 = load_egress_config(store.egress_path)
    assert raw2["password"] == "proxy-password-value"
    assert raw2["username"] == "clash-user-2"

    cleared = client.put("/web/api/proxy", headers=headers, json={"clear_password": True})
    assert cleared.status_code == 200
    assert cleared.json()["password_set"] is False

    invalid = client.put(
        "/web/api/proxy",
        headers=headers,
        json={"enabled": True, "proxy_url": "socks5://example.com:1080"},
    )
    assert invalid.status_code == 400


def test_admin_search_test_requires_csrf_and_returns_results(admin_env) -> None:
    client, _ = admin_env
    csrf = _login(client)
    body = {"q": "python", "count": 2}
    assert client.post("/web/api/search-test", json=body).status_code == 403
    response = client.post("/web/api/search-test", json=body, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data["results"]) >= 1


def test_admin_engine_preferences_filter_default_and_explicit_search(admin_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = admin_env
    csrf = _login(client)
    headers = {"X-CSRF-Token": csrf}

    listing = client.get("/web/api/engines").json()
    assert listing["summary"]["total"] >= 3
    brave = next(e for e in listing["engines"] if e["name"] == "brave")
    assert brave["enabled"] is True and brave["agentsearch_enabled"] is True

    updated = client.put("/web/api/engines", json={"engines": {"brave": False}}, headers=headers)
    assert updated.status_code == 200, updated.text
    brave = next(e for e in updated.json()["engines"] if e["name"] == "brave")
    assert brave["agentsearch_enabled"] is False

    # Explicit requests for an AgentSearch-disabled engine are rejected.
    explicit = client.get("/search", params={"q": "python", "engines": "brave"})
    assert explicit.status_code == 400

    class RecordingFakeSearxngClient(FakeSearxngClient):
        def __init__(self) -> None:
            self.search_params: list[dict] = []

        async def get(self, url: str, params: dict | None = None, timeout: float | None = None, **kwargs):
            if url.endswith("/search"):
                self.search_params.append(dict(params or {}))
            return await super().get(url, params=params, timeout=timeout, **kwargs)

    fake = RecordingFakeSearxngClient()
    monkeypatch.setattr(main, "http_client", fake)
    main.cache.clear()

    default = client.get("/search", params={"q": "python default filter", "count": 1})
    assert default.status_code == 200, default.text
    assert any(
        "duckduckgo" in str(p.get("engines", "")) and "brave" not in str(p.get("engines", ""))
        for p in fake.search_params
    )

    # Named strategy mode filters disabled engines from its SearXNG pack.
    fake.search_params.clear()
    mode = client.get("/search", params={"q": "python mode filter", "count": 1, "mode": "general"})
    assert mode.status_code == 200, mode.text
    assert any("duckduckgo" in str(p.get("engines", "")) for p in fake.search_params)
    assert all("brave" not in str(p.get("engines", "")) for p in fake.search_params)

    reset = client.post("/web/api/engines/reset", headers=headers)
    assert reset.status_code == 200
    assert all(e["agentsearch_enabled"] for e in reset.json()["engines"] if e["enabled"])


def test_searxng_control_routes_proxy_and_validate(admin_env, monkeypatch) -> None:
    client, _ = admin_env
    csrf = _login(client)
    headers = {"X-CSRF-Token": csrf}
    calls: list[tuple] = []

    async def fake_ctl(method, path, payload=None):
        calls.append((method, path, payload))
        return {"ok": True, "path": path, "payload": payload}

    monkeypatch.setattr("app.admin.routes._searxng_ctl_request", fake_ctl)

    assert client.get("/web/api/searxng/settings").json()["path"] == "/settings"

    no_csrf = client.put("/web/api/searxng/global", json={"safe_search": 1})
    assert no_csrf.status_code == 403

    updated = client.put("/web/api/searxng/global", headers=headers, json={"safe_search": 1})
    assert updated.status_code == 200
    assert calls[-1] == ("PUT", "/settings/global", {"safe_search": 1})

    empty_engines = client.put("/web/api/searxng/engines", headers=headers, json={"engines": {}})
    assert empty_engines.status_code == 400
    engines = client.put("/web/api/searxng/engines", headers=headers, json={"engines": {"bing": {"weight": 1}}})
    assert engines.status_code == 200
    assert calls[-1] == ("PUT", "/settings/engines", {"engines": {"bing": {"weight": 1}}})

    raw = client.put("/web/api/searxng/raw", headers=headers, json={"yaml": "search: {formats: [json]}"})
    assert raw.status_code == 200
    assert calls[-1][1] == "/settings/raw"
    empty_raw = client.put("/web/api/searxng/raw", headers=headers, json={"yaml": "  "})
    assert empty_raw.status_code == 400

    assert client.get("/web/api/searxng/backups").status_code == 200
    assert client.post("/web/api/searxng/backups", headers=headers).status_code == 200
    bad_name = client.post("/web/api/searxng/rollback", headers=headers, json={"name": "../x.yml"})
    assert bad_name.status_code == 400
    rollback = client.post("/web/api/searxng/rollback", headers=headers, json={"name": "settings-1.yml"})
    assert rollback.status_code == 200
    assert calls[-1] == ("POST", "/rollback", {"name": "settings-1.yml"})


def test_searxng_control_route_reports_missing_config(admin_env, monkeypatch) -> None:
    client, _ = admin_env
    _login(client)
    monkeypatch.delenv("SEARXNG_CONTROL_URL", raising=False)
    response = client.get("/web/api/searxng/settings")
    assert response.status_code == 503
    assert "SEARXNG_CONTROL_URL" in response.json()["detail"]
