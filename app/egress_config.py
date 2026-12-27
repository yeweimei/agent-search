"""Shared egress proxy configuration.

The JSON file is written by the admin API and read by ``egress-proxy`` on each
new connection.  Keeping it as a tiny standalone file makes changes effective
without recreating SearXNG or either of the forwarding proxies.
"""

from __future__ import annotations

import copy
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

CHANNELS = ("search", "api", "browser", "crawl")

DEFAULT_CONFIG: dict = {
    "enabled": False,
    "proxy_url": "",
    "username": "",
    "password": "",
    "no_proxy": "localhost,127.0.0.1,::1",
    "channels": {"search": True, "api": True, "browser": True, "crawl": True},
    "updated_at": 0.0,
}


class EgressConfigError(ValueError):
    """Invalid egress proxy configuration."""


def config_path(path: str | os.PathLike[str] | None = None) -> Path:
    if path is not None:
        return Path(path)
    override = os.getenv("EGRESS_CONFIG_PATH", "").strip()
    if override:
        return Path(override)
    return Path(os.getenv("DATA_DIR", "data")) / "egress.json"


def _coerce_bool(value: object, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    raise EgressConfigError(f"{field} must be a boolean")


def _validated_proxy_url(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme != "http":
        raise EgressConfigError("仅支持 http:// 形式的上游代理地址")
    if not parsed.hostname:
        raise EgressConfigError("上游代理地址缺少主机名")
    # Accessing .port validates numeric range and raises ValueError.
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise EgressConfigError("上游代理端口超出范围")
    return value


def normalize_egress_config(payload: dict, existing: dict | None = None) -> dict:
    """Validate a panel update and preserve an existing password when omitted."""
    if not isinstance(payload, dict):
        raise EgressConfigError("配置必须是 JSON 对象")
    base = copy.deepcopy(DEFAULT_CONFIG)
    if existing:
        base.update(existing)
        base["channels"] = {**DEFAULT_CONFIG["channels"], **(existing.get("channels") or {})}

    result = copy.deepcopy(base)
    if "enabled" in payload:
        result["enabled"] = _coerce_bool(payload["enabled"], "enabled")
    if "proxy_url" in payload:
        result["proxy_url"] = _validated_proxy_url(str(payload.get("proxy_url") or ""))
    if "username" in payload:
        result["username"] = str(payload.get("username") or "").strip()
    if "no_proxy" in payload:
        result["no_proxy"] = str(payload.get("no_proxy") or "").strip()

    new_password = payload.get("password")
    if payload.get("clear_password"):
        result["password"] = ""
    elif new_password:
        result["password"] = str(new_password)

    incoming_channels = payload.get("channels")
    if incoming_channels is not None:
        if not isinstance(incoming_channels, dict):
            raise EgressConfigError("channels 必须是对象")
        channels = dict(result.get("channels") or {})
        for channel in CHANNELS:
            if channel in incoming_channels:
                channels[channel] = _coerce_bool(incoming_channels[channel], f"channels.{channel}")
        result["channels"] = channels

    if result["enabled"] and not result["proxy_url"]:
        raise EgressConfigError("启用代理前必须填写上游代理地址")
    result["updated_at"] = time.time()
    return result


def load_egress_config(path: str | os.PathLike[str] | None = None) -> dict:
    """Read the active config.

    A missing file means "direct mode".  A file that exists but is corrupted
    raises EgressConfigError so callers fail closed instead of silently
    bypassing a configured proxy.
    """
    p = config_path(path)
    if not p.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EgressConfigError(f"无法读取代理配置: {exc}") from exc
    if not isinstance(raw, dict):
        raise EgressConfigError("代理配置格式错误")
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(raw)
    channels = copy.deepcopy(DEFAULT_CONFIG["channels"])
    if isinstance(raw.get("channels"), dict):
        for channel in CHANNELS:
            channels[channel] = bool(raw["channels"].get(channel, True))
    cfg["channels"] = channels
    # Validate URL shape again so a hand-edited file cannot enable an unsupported proxy.
    if cfg.get("proxy_url"):
        cfg["proxy_url"] = _validated_proxy_url(str(cfg["proxy_url"]))
    return cfg


def write_egress_config(config: dict, path: str | os.PathLike[str] | None = None) -> dict:
    p = config_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    normalized = normalize_egress_config(config, config) if "updated_at" not in config else config
    fd, tmp_name = tempfile.mkstemp(prefix=".egress-", suffix=".json", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(normalized, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_name, p)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return normalized


def public_egress_config(config: dict) -> dict:
    """Return a response-safe view without the upstream password."""
    cfg = copy.deepcopy(config)
    cfg["password_set"] = bool(cfg.get("password"))
    cfg.pop("password", None)
    return cfg


def _host_matches_no_proxy(host: str, no_proxy: str) -> bool:
    host = (host or "").strip().lower().strip(".")
    if not host:
        return False
    for raw in (no_proxy or "").replace(";", ",").split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        # Strip an optional port from a no_proxy entry.
        if entry.startswith("[") and "]" in entry:
            entry = entry[1 : entry.index("]")]
        elif entry.count(":") == 1 and "." in entry:
            entry = entry.split(":", 1)[0]
        entry = entry.lstrip(".").strip(".")
        if not entry:
            continue
        if host == entry or host.endswith("." + entry):
            return True
    return False


def proxy_should_be_used(config: dict, channel: str, target_host: str) -> bool:
    if not config.get("enabled"):
        return False
    if channel not in CHANNELS:
        raise EgressConfigError(f"未知流量通道: {channel}")
    if not (config.get("channels") or {}).get(channel, True):
        return False
    if _host_matches_no_proxy(target_host, str(config.get("no_proxy") or "")):
        return False
    if not config.get("proxy_url"):
        raise EgressConfigError("代理已启用但未配置上游代理地址")
    return True


def proxy_credentials(config: dict) -> tuple[str, str]:
    username = str(config.get("username") or "")
    password = str(config.get("password") or "")
    parsed = urlsplit(str(config.get("proxy_url") or ""))
    if not username and parsed.username:
        username = unquote(parsed.username)
    if not password and parsed.password:
        password = unquote(parsed.password)
    return username, password


def bootstrap_config_from_env() -> dict:
    """Build the initial file config for fresh deployments."""
    enabled = _coerce_bool(os.getenv("EGRESS_BOOTSTRAP_ENABLED", "false"), "EGRESS_BOOTSTRAP_ENABLED")
    url = os.getenv("EGRESS_BOOTSTRAP_PROXY_URL", "").strip()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["enabled"] = bool(enabled and url)
    cfg["proxy_url"] = _validated_proxy_url(url) if url else ""
    cfg["username"] = os.getenv("EGRESS_BOOTSTRAP_PROXY_USERNAME", "")
    cfg["password"] = os.getenv("EGRESS_BOOTSTRAP_PROXY_PASSWORD", "")
    cfg["updated_at"] = time.time()
    return cfg
