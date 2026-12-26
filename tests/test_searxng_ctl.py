from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app import searxng_ctl

TOKEN = "test-control-token"
BASE_SETTINGS = """use_default_settings: true
general:
  instance_name: "Test SearXNG"
search:
  safe_search: 0
  formats:
    - html
    - json
server:
  secret_key: "super-secret-key"
  limiter: false
  image_proxy: false
outgoing:
  request_timeout: 3.0
  max_request_timeout: 10.0
engines:
  - name: bing
    engine: bing
    shortcut: b
    disabled: false
    weight: 0.8
  - name: brave
    engine: brave
    shortcut: br
    disabled: false
"""


@pytest.fixture
def ctl_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    settings = tmp_path / "settings.yml"
    settings.write_text(BASE_SETTINGS, encoding="utf-8")
    backups = tmp_path / "backups"
    monkeypatch.setattr(searxng_ctl, "SETTINGS_PATH", settings)
    monkeypatch.setattr(searxng_ctl, "BACKUP_DIR", backups)
    monkeypatch.setattr(searxng_ctl, "CONTROL_TOKEN", TOKEN)
    monkeypatch.setattr(searxng_ctl, "HEALTH_TIMEOUT", 1.0)
    monkeypatch.setattr(searxng_ctl, "ROLLBACK_HEALTH_TIMEOUT", 1.0)

    state = {"restarts": [], "healthy": True, "names": {"bing", "brave"}}

    async def fake_restart():
        state["restarts"].append("restart")

    async def fake_wait(timeout):
        return bool(state["healthy"])

    async def fake_names():
        return set(state["names"])

    monkeypatch.setattr(searxng_ctl, "_docker_restart", fake_restart)
    monkeypatch.setattr(searxng_ctl, "_wait_healthy", fake_wait)
    monkeypatch.setattr(searxng_ctl, "_live_engine_names", fake_names)
    with TestClient(searxng_ctl.app) as client:
        yield client, settings, backups, state


def _headers() -> dict[str, str]:
    return {"X-Control-Token": TOKEN}


def test_requires_token(ctl_env) -> None:
    client, *_ = ctl_env
    assert client.get("/live").status_code == 200
    assert client.get("/settings").status_code == 401
    assert client.get("/settings", headers={"X-Control-Token": "wrong"}).status_code == 401


def test_settings_view_redacts_secret_and_lists_override(ctl_env) -> None:
    client, *_ = ctl_env
    response = client.get("/settings", headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["global"]["instance_name"] == "Test SearXNG"
    assert data["global"]["safe_search"] == 0
    assert data["global"]["request_timeout"] == 3.0
    assert [e["name"] for e in data["engines"]] == ["bing", "brave"]
    bing = next(e for e in data["engines"] if e["name"] == "bing")
    assert bing["weight"] == 0.8
    assert "super-secret-key" not in data["raw"]
    assert searxng_ctl.PLACEHOLDER in data["raw"]


def test_update_global_applies_backup_and_restart(ctl_env) -> None:
    client, settings, backups, state = ctl_env
    response = client.put(
        "/settings/global",
        headers=_headers(),
        json={"safe_search": 1, "request_timeout": 5, "limiter": True, "instance_name": " 新名字 "},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["changed"] is True and body["restarted"] is True
    assert body["backup"].startswith("settings-")
    doc = yaml.safe_load(settings.read_text(encoding="utf-8"))
    assert doc["search"]["safe_search"] == 1
    assert doc["outgoing"]["request_timeout"] == 5.0
    assert doc["server"]["limiter"] is True
    assert doc["general"]["instance_name"] == "新名字"
    assert doc["server"]["secret_key"] == "super-secret-key"
    assert state["restarts"] == ["restart"]
    assert len(list(backups.glob("settings-*.yml"))) == 1
    history = client.get("/backups", headers=_headers()).json()["history"]
    assert any(h.get("event") == "apply" and h.get("ok") is True for h in history)


def test_update_global_rejects_invalid_values(ctl_env) -> None:
    client, *_ = ctl_env
    bad = client.put("/settings/global", headers=_headers(), json={"request_timeout": 200})
    assert bad.status_code == 400
    bad2 = client.put("/settings/global", headers=_headers(), json={"max_request_timeout": 1, "request_timeout": 5})
    assert bad2.status_code == 400
    bad3 = client.put("/settings/global", headers=_headers(), json={"unknown": 1})
    assert bad3.status_code == 400


def test_update_engines_merge_add_and_validation(ctl_env) -> None:
    client, settings, _backups, state = ctl_env
    state["names"] = {"bing", "brave", "wikipedia"}
    response = client.put(
        "/settings/engines",
        headers=_headers(),
        json={"engines": {
            "bing": {"weight": 1.1, "timeout": 4},
            "brave": {"disabled": True},
            "wikipedia": {"disabled": False},
        }},
    )
    assert response.status_code == 200, response.text
    doc = yaml.safe_load(settings.read_text(encoding="utf-8"))
    engines = {e["name"]: e for e in doc["engines"]}
    assert engines["bing"]["weight"] == 1.1
    assert engines["bing"]["timeout"] == 4.0
    assert engines["brave"]["disabled"] is True
    assert engines["wikipedia"] == {"name": "wikipedia", "disabled": False}

    # Removing an override entry
    response = client.put("/settings/engines", headers=_headers(), json={"engines": {"wikipedia": None}})
    assert response.status_code == 200, response.text
    doc = yaml.safe_load(settings.read_text(encoding="utf-8"))
    assert "wikipedia" not in {e["name"] for e in doc["engines"]}

    # Reset weight -> field removed
    response = client.put("/settings/engines", headers=_headers(), json={"engines": {"bing": {"weight": None}}})
    assert response.status_code == 200, response.text
    doc = yaml.safe_load(settings.read_text(encoding="utf-8"))
    bing = next(e for e in doc["engines"] if e["name"] == "bing")
    assert "weight" not in bing

    unknown = client.put("/settings/engines", headers=_headers(), json={"engines": {"nope": {"disabled": True}}})
    assert unknown.status_code == 400
    bad_weight = client.put("/settings/engines", headers=_headers(), json={"engines": {"bing": {"weight": -1}}})
    assert bad_weight.status_code == 400
    bad_field = client.put("/settings/engines", headers=_headers(), json={"engines": {"bing": {"engine": "x"}}})
    assert bad_field.status_code == 400


def test_raw_edit_keeps_existing_secret(ctl_env) -> None:
    client, settings, *_ = ctl_env
    raw = client.get("/settings", headers=_headers()).json()["raw"]
    edited = raw.replace("instance_name: Test SearXNG", "instance_name: Edited Instance")
    assert searxng_ctl.PLACEHOLDER in edited
    response = client.put("/settings/raw", headers=_headers(), json={"yaml": edited, "note": "raw test"})
    assert response.status_code == 200, response.text
    doc = yaml.safe_load(settings.read_text(encoding="utf-8"))
    assert doc["general"]["instance_name"] == "Edited Instance"
    assert doc["server"]["secret_key"] == "super-secret-key"


def test_raw_noop_save_does_not_restart(ctl_env) -> None:
    client, settings, _backups, state = ctl_env
    before = settings.read_text(encoding="utf-8")
    raw = client.get("/settings", headers=_headers()).json()["raw"]
    response = client.put("/settings/raw", headers=_headers(), json={"yaml": raw})
    assert response.status_code == 200, response.text
    assert response.json()["changed"] is False
    assert state["restarts"] == []
    assert settings.read_text(encoding="utf-8") == before


def test_raw_edit_validation_errors(ctl_env) -> None:
    client, settings, *_ = ctl_env
    before = settings.read_text(encoding="utf-8")
    response = client.put(
        "/settings/raw",
        headers=_headers(),
        json={"yaml": "use_default_settings: true\nsearch:\n  formats: [html]\nserver:\n  secret_key: x\n"},
    )
    assert response.status_code == 400
    assert "json" in response.json()["detail"]
    assert settings.read_text(encoding="utf-8") == before
    broken = client.put("/settings/raw", headers=_headers(), json={"yaml": "a: [1, 2"})
    assert broken.status_code == 400
    assert settings.read_text(encoding="utf-8") == before


def test_failed_health_check_rolls_back(ctl_env) -> None:
    client, settings, _backups, state = ctl_env
    before = settings.read_text(encoding="utf-8")
    state["healthy"] = False
    response = client.put("/settings/global", headers=_headers(), json={"safe_search": 2})
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail["rolled_back"] is True
    assert detail["rollback_healthy"] is False
    assert "已写回原配置" in detail["message"]
    assert settings.read_text(encoding="utf-8") == before
    assert state["restarts"] == ["restart", "restart"]


def test_failed_health_check_rollback_recovers(ctl_env) -> None:
    client, settings, _backups, state = ctl_env
    before = settings.read_text(encoding="utf-8")
    calls = {"n": 0}

    async def flaky_wait(timeout):
        calls["n"] += 1
        return calls["n"] > 1  # first (new config) fails, rollback passes

    searxng_ctl._wait_healthy = flaky_wait  # type: ignore[assignment]
    response = client.put("/settings/global", headers=_headers(), json={"safe_search": 2})
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail["rolled_back"] is True and detail["rollback_healthy"] is True
    assert "已恢复" in detail["message"]
    assert settings.read_text(encoding="utf-8") == before


def test_manual_backup_and_rollback(ctl_env) -> None:
    client, settings, _backups, _state = ctl_env
    backup = client.post("/backups", headers=_headers()).json()["backup"]
    assert backup.endswith(".yml")
    changed = client.put("/settings/global", headers=_headers(), json={"safe_search": 2})
    assert changed.status_code == 200
    assert yaml.safe_load(settings.read_text(encoding="utf-8"))["search"]["safe_search"] == 2
    restored = client.post("/rollback", headers=_headers(), json={"name": backup})
    assert restored.status_code == 200, restored.text
    assert yaml.safe_load(settings.read_text(encoding="utf-8"))["search"]["safe_search"] == 0
    bad = client.post("/rollback", headers=_headers(), json={"name": "../escape.yml"})
    assert bad.status_code == 400
