"""SearXNG native settings control sidecar.

Owns SearXNG's native ``settings.yml`` (``/etc/searxng/settings.yml``):
validate edits, back up the current file, write atomically, restart only the
configured SearXNG container through the Docker Engine API (unix socket), wait
for it to become healthy and otherwise restore the previous file and restart
again. Runs as a dedicated least-privilege container on the internal network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml
from fastapi import Body, Depends, FastAPI, Header, HTTPException

SETTINGS_PATH = Path(os.getenv("SEARXNG_SETTINGS_PATH", "/etc/searxng/settings.yml"))
BACKUP_DIR = Path(os.getenv("SEARXNG_BACKUP_DIR", "/app/backups"))
SEARXNG_URL = os.getenv("SEARXNG_URL", "http://searxng:8080").rstrip("/")
SEARXNG_CONTAINER = os.getenv("SEARXNG_CONTAINER", "agent-search-searxng")
DOCKER_SOCKET = os.getenv("DOCKER_SOCKET", "/var/run/docker.sock")
CONTROL_TOKEN = os.getenv("SEARXNG_CONTROL_TOKEN", "")
HEALTH_TIMEOUT = float(os.getenv("SEARXNG_HEALTH_TIMEOUT", "45"))
ROLLBACK_HEALTH_TIMEOUT = float(os.getenv("SEARXNG_ROLLBACK_HEALTH_TIMEOUT", "45"))
MAX_BACKUPS = int(os.getenv("SEARXNG_MAX_BACKUPS", "20"))

PLACEHOLDER = "__KEEP_EXISTING__"
SECRET_KEYS = {"secret_key", "api_key", "password", "token", "access_token", "client_secret"}
BACKUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.yml$")

GLOBAL_FIELDS: dict[str, tuple[str, str]] = {
    "instance_name": ("general", "instance_name"),
    "safe_search": ("search", "safe_search"),
    "autocomplete": ("search", "autocomplete"),
    "default_lang": ("search", "default_lang"),
    "max_page": ("search", "max_page"),
    "request_timeout": ("outgoing", "request_timeout"),
    "max_request_timeout": ("outgoing", "max_request_timeout"),
    "limiter": ("server", "limiter"),
    "image_proxy": ("server", "image_proxy"),
}
ENGINE_PATCH_KEYS = {"disabled", "weight", "timeout"}

app = FastAPI(title="AgentSearch SearXNG control", docs_url=None, redoc_url=None, openapi_url=None)
_apply_lock = asyncio.Lock()


# --------------------------------------------------------------------------- auth
def require_token(x_control_token: str | None = Header(default=None, alias="X-Control-Token")) -> None:
    if not CONTROL_TOKEN:
        raise HTTPException(status_code=503, detail="SEARXNG_CONTROL_TOKEN is not configured")
    if not x_control_token or not secrets.compare_digest(x_control_token, CONTROL_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid control token")


# ------------------------------------------------------------------------ helpers
def _read_text() -> str:
    try:
        return SETTINGS_PATH.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=f"settings.yml not found at {SETTINGS_PATH}") from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Unable to read settings.yml: {exc}") from exc


def _load_doc(text: str) -> dict[str, Any]:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML 解析失败：{exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("settings.yml 顶层必须是映射（key: value）")
    return doc


def _dump(doc: dict[str, Any]) -> str:
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _redact(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in SECRET_KEYS and isinstance(v, str) and v and v != PLACEHOLDER:
                out[k] = PLACEHOLDER
            else:
                out[k] = _redact(v)
        return out
    if isinstance(node, list):
        return [_redact(v) for v in node]
    return node


def _restore_secrets(new_node: Any, old_node: Any) -> Any:
    """Replace placeholder secret values in the edited document with old values."""
    if isinstance(new_node, dict):
        old_dict = old_node if isinstance(old_node, dict) else {}
        out: dict[str, Any] = {}
        for k, v in new_node.items():
            if k in SECRET_KEYS and isinstance(v, str) and v == PLACEHOLDER:
                if k in old_dict:
                    out[k] = old_dict[k]
                else:
                    out[k] = v
            else:
                out[k] = _restore_secrets(v, old_dict.get(k))
        return out
    if isinstance(new_node, list):
        old_list = old_node if isinstance(old_node, list) else []
        by_name = {x.get("name"): x for x in old_list if isinstance(x, dict) and isinstance(x.get("name"), str)}
        if by_name and any(isinstance(x, dict) and isinstance(x.get("name"), str) for x in new_node):
            return [
                _restore_secrets(x, by_name.get(x.get("name"), {})) if isinstance(x, dict) else _restore_secrets(x, {})
                for x in new_node
            ]
        return [
            _restore_secrets(v, old_list[i] if i < len(old_list) else {})
            for i, v in enumerate(new_node)
        ]
    return new_node


def _validate(doc: dict[str, Any]) -> None:
    """Validate the parts of settings.yml that AgentSearch and a safe restart depend on."""
    if not isinstance(doc.get("use_default_settings", None), (bool, dict, type(None))):
        raise ValueError("use_default_settings 必须是布尔值或映射")

    search = doc.get("search")
    if not isinstance(search, dict):
        raise ValueError("缺少 search 配置段")
    formats = search.get("formats")
    if not isinstance(formats, list) or "json" not in formats:
        raise ValueError("search.formats 必须包含 json（AgentSearch 依赖 JSON 输出）")
    if "safe_search" in search and search["safe_search"] not in (0, 1, 2):
        raise ValueError("search.safe_search 只能是 0、1、2")
    if "max_page" in search and not (isinstance(search["max_page"], int) and not isinstance(search["max_page"], bool)
                                     and 1 <= search["max_page"] <= 100):
        raise ValueError("search.max_page 必须是 1–100 的整数")
    if "default_lang" in search and (not isinstance(search["default_lang"], str) or not search["default_lang"].strip()):
        raise ValueError("search.default_lang 不能为空")
    if "autocomplete" in search and not isinstance(search["autocomplete"], str):
        raise ValueError("search.autocomplete 必须是字符串")
    if "instance_name" in (doc.get("general") or {}) and not isinstance(doc["general"]["instance_name"], str):
        raise ValueError("general.instance_name 必须是字符串")

    server = doc.get("server")
    if not isinstance(server, dict):
        raise ValueError("缺少 server 配置段")
    secret_key = server.get("secret_key")
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise ValueError("server.secret_key 不能为空")
    if secret_key == PLACEHOLDER:
        raise ValueError("server.secret_key 仍为占位符，未匹配到原密钥")
    for key in ("limiter", "image_proxy"):
        if key in server and not isinstance(server[key], bool):
            raise ValueError(f"server.{key} 必须是布尔值")

    outgoing = doc.get("outgoing") or {}
    if not isinstance(outgoing, dict):
        raise ValueError("outgoing 必须是映射")
    for key, upper in (("request_timeout", 120), ("max_request_timeout", 300)):
        if key in outgoing:
            value = outgoing[key]
            if not _is_number(value) or not (0 < float(value) <= upper):
                raise ValueError(f"outgoing.{key} 必须是 0–{upper} 秒之间的数字")
    if ("request_timeout" in outgoing and "max_request_timeout" in outgoing
            and float(outgoing["max_request_timeout"]) < float(outgoing["request_timeout"])):
        raise ValueError("outgoing.max_request_timeout 不能小于 request_timeout")

    engines = doc.get("engines")
    if engines is not None:
        if not isinstance(engines, list):
            raise ValueError("engines 必须是列表")
        seen: set[str] = set()
        for i, entry in enumerate(engines):
            if not isinstance(entry, dict):
                raise ValueError(f"engines[{i}] 必须是映射")
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"engines[{i}].name 不能为空")
            if name in seen:
                raise ValueError(f"engines 中存在重复的 name：{name}")
            seen.add(name)
            if "engine" in entry and (not isinstance(entry["engine"], str) or not entry["engine"].strip()):
                raise ValueError(f"引擎 {name} 的 engine 字段必须是非空字符串")
            if "disabled" in entry and not isinstance(entry["disabled"], bool):
                raise ValueError(f"引擎 {name} 的 disabled 必须是布尔值")
            if "weight" in entry and (not _is_number(entry["weight"]) or not (0 <= float(entry["weight"]) <= 100)):
                raise ValueError(f"引擎 {name} 的 weight 必须是 0–100 的数字")
            if "timeout" in entry and (not _is_number(entry["timeout"]) or not (0 < float(entry["timeout"]) <= 120)):
                raise ValueError(f"引擎 {name} 的 timeout 必须是 0–120 秒之间的数字")
            if "categories" in entry and not isinstance(entry["categories"], list):
                raise ValueError(f"引擎 {name} 的 categories 必须是列表")


# ---------------------------------------------------------------------- backups
def _ensure_backup_dir() -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)


def _prune_backups() -> None:
    files = sorted(BACKUP_DIR.glob("*.yml"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[MAX_BACKUPS:]:
        try:
            old.unlink()
        except OSError:
            pass


def _create_backup(text: str, note: str = "") -> str:
    _ensure_backup_dir()
    now = datetime.now()
    name = f"settings-{now.strftime('%Y%m%d-%H%M%S')}-{now.microsecond // 1000:03d}.yml"
    path = BACKUP_DIR / name
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    _audit({"event": "backup", "backup": name, "note": note})
    _prune_backups()
    return name


def _audit(entry: dict[str, Any]) -> None:
    try:
        _ensure_backup_dir()
        payload = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
        log_path = BACKUP_DIR / "audit.jsonl"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        # Auditing must never break a config apply.
        pass


def _read_history(limit: int = 20) -> list[dict[str, Any]]:
    log_path = BACKUP_DIR / "audit.jsonl"
    if not log_path.exists():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# ----------------------------------------------------------- write / restart / health
def _write_settings(text: str) -> None:
    try:
        st = SETTINGS_PATH.stat()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail="settings.yml not found") from exc
    tmp = SETTINGS_PATH.with_name(f".{SETTINGS_PATH.name}.tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, st.st_mode & 0o777)
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except (PermissionError, AttributeError):
        pass
    os.replace(tmp, SETTINGS_PATH)


async def _docker_restart() -> None:
    transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCKET)
    async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=30.0) as client:
        version = await client.get("/version")
        version.raise_for_status()
        api_version = str(version.json().get("ApiVersion") or "").strip()
        prefix = f"/v{api_version}" if api_version else ""
        response = await client.post(
            f"{prefix}/containers/{quote(SEARXNG_CONTAINER, safe='')}/restart",
            params={"t": "10"},
        )
        if response.status_code not in (204, 304):
            raise RuntimeError(f"Docker restart failed: HTTP {response.status_code} {response.text[:200]}")


async def _wait_healthy(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=4.0) as client:
        while time.monotonic() < deadline:
            try:
                health = await client.get(f"{SEARXNG_URL}/healthz")
                if health.status_code == 200:
                    config = await client.get(f"{SEARXNG_URL}/config")
                    if config.status_code == 200:
                        payload = config.json()
                        if isinstance(payload, dict) and (payload.get("engines") or []):
                            return True
            except Exception:
                pass
            await asyncio.sleep(1.2)
    return False


async def _live_engine_names() -> set[str] | None:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{SEARXNG_URL}/config")
            response.raise_for_status()
            engines = response.json().get("engines") or []
            return {str(e.get("name")) for e in engines if isinstance(e, dict) and e.get("name")}
    except Exception:
        return None


# -------------------------------------------------------------------- apply flow
async def _apply_document(new_doc: dict[str, Any], note: str) -> dict[str, Any]:
    try:
        _validate(new_doc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    new_text = _dump(new_doc)
    old_text = _read_text()
    try:
        old_doc = _load_doc(old_text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if _dump(old_doc) == new_text:
        return {"ok": True, "changed": False, "restarted": False, "backup": None, "note": "配置没有变化"}

    async with _apply_lock:
        backup = _create_backup(old_text, note)
        _write_settings(new_text)
        restarted = False
        failure: str | None = None
        try:
            await _docker_restart()
            restarted = True
        except Exception as exc:  # noqa: BLE001
            failure = f"重启 SearXNG 失败：{exc}"
        healthy = False
        if failure is None:
            healthy = await _wait_healthy(HEALTH_TIMEOUT)
            if not healthy:
                failure = f"SearXNG 重启后 {int(HEALTH_TIMEOUT)} 秒内健康检查未通过"
        if healthy:
            _audit({"event": "apply", "ok": True, "note": note, "backup": backup})
            return {"ok": True, "changed": True, "restarted": restarted, "backup": backup, "note": note}

        # Failure -> restore previous content and restart again.
        rolled_back = False
        rollback_healthy = False
        rollback_error: str | None = None
        try:
            _write_settings(old_text)
            await _docker_restart()
            rolled_back = True
            rollback_healthy = await _wait_healthy(ROLLBACK_HEALTH_TIMEOUT)
            if not rollback_healthy:
                rollback_error = f"回滚后 {int(ROLLBACK_HEALTH_TIMEOUT)} 秒内健康检查未通过"
        except Exception as exc:  # noqa: BLE001
            rollback_error = str(exc)
        _audit({
            "event": "apply",
            "ok": False,
            "note": note,
            "backup": backup,
            "error": failure,
            "rolled_back": rolled_back,
            "rollback_healthy": rollback_healthy,
            "rollback_error": rollback_error,
        })
        if rollback_healthy:
            message = f"{failure}；已自动回滚到修改前的配置，SearXNG 已恢复"
        elif rolled_back:
            message = f"{failure}；已写回原配置并重启，但健康检查仍未通过（{rollback_error}），请查看 SearXNG 日志"
        else:
            message = f"{failure}；自动回滚也未完成（{rollback_error}），请手动检查 SearXNG"
        raise HTTPException(status_code=502, detail={
            "message": message,
            "rolled_back": rolled_back,
            "rollback_healthy": rollback_healthy,
            "backup": backup,
        })


# ------------------------------------------------------------------- view models
def _collect_global(doc: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, (section, field) in GLOBAL_FIELDS.items():
        value = (doc.get(section) or {}).get(field) if isinstance(doc.get(section), dict) else None
        out[key] = value
    return out


def _collect_engine_overrides(doc: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in doc.get("engines") or []:
        if isinstance(entry, dict) and entry.get("name"):
            out.append({
                "name": entry["name"],
                "disabled": entry.get("disabled"),
                "weight": entry.get("weight"),
                "timeout": entry.get("timeout"),
                "has_engine": "engine" in entry,
                "shortcut": entry.get("shortcut"),
            })
    return out


# --------------------------------------------------------------------- endpoints
@app.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/settings", dependencies=[Depends(require_token)])
async def get_settings() -> dict[str, Any]:
    text = _read_text()
    try:
        doc = _load_doc(text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    stat = SETTINGS_PATH.stat()
    return {
        "global": _collect_global(doc),
        "engines": _collect_engine_overrides(doc),
        "raw": _dump(_redact(doc)),
        "meta": {
            "updated_at": stat.st_mtime,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "override_count": len(_collect_engine_overrides(doc)),
        },
    }


@app.put("/settings/global", dependencies=[Depends(require_token)])
async def update_global(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    unknown = set(payload) - set(GLOBAL_FIELDS)
    if unknown:
        raise HTTPException(status_code=400, detail=f"不支持的设置项：{', '.join(sorted(unknown))}")
    if not payload:
        raise HTTPException(status_code=400, detail="没有需要更新的设置项")
    old_text = _read_text()
    try:
        doc = _load_doc(old_text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    for key, value in payload.items():
        section, field = GLOBAL_FIELDS[key]
        target = doc.setdefault(section, {})
        if not isinstance(target, dict):
            raise HTTPException(status_code=400, detail=f"{section} 配置段不是映射，无法修改 {key}")
        if value is None:
            target.pop(field, None)
            continue
        if key == "instance_name":
            if not isinstance(value, str) or not value.strip() or len(value) > 120:
                raise HTTPException(status_code=400, detail="实例名称必须是 1–120 个字符的字符串")
            value = value.strip()
        elif key == "safe_search":
            if value not in (0, 1, 2) or isinstance(value, bool):
                raise HTTPException(status_code=400, detail="safe_search 只能是 0、1、2")
        elif key in ("autocomplete", "default_lang"):
            if not isinstance(value, str):
                raise HTTPException(status_code=400, detail=f"{key} 必须是字符串")
            value = value.strip()
            if key == "default_lang" and not value:
                raise HTTPException(status_code=400, detail="default_lang 不能为空")
        elif key == "max_page":
            if not isinstance(value, int) or isinstance(value, bool) or not (1 <= value <= 100):
                raise HTTPException(status_code=400, detail="max_page 必须是 1–100 的整数")
        elif key in ("request_timeout", "max_request_timeout"):
            upper = 120 if key == "request_timeout" else 300
            if not _is_number(value) or not (0 < float(value) <= upper):
                raise HTTPException(status_code=400, detail=f"{key} 必须是 0–{upper} 秒之间的数字")
            value = float(value)
        elif key in ("limiter", "image_proxy"):
            if not isinstance(value, bool):
                raise HTTPException(status_code=400, detail=f"{key} 必须是布尔值")
        target[field] = value

    try:
        _validate(doc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _apply_document(doc, "更新全局设置")


@app.put("/settings/engines", dependencies=[Depends(require_token)])
async def update_engines(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    changes = payload.get("engines")
    if not isinstance(changes, dict) or not changes:
        raise HTTPException(status_code=400, detail="engines 必须是非空对象：{引擎名: 补丁或 null}")
    if len(changes) > 100:
        raise HTTPException(status_code=400, detail="一次最多修改 100 个引擎")

    names = await _live_engine_names()
    if names is not None:
        unknown = sorted(name for name in changes if name not in names)
        if unknown:
            raise HTTPException(status_code=400, detail=f"未知引擎：{', '.join(unknown[:5])}")

    old_text = _read_text()
    try:
        doc = _load_doc(old_text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    entries = doc.get("engines")
    if entries is None:
        entries = []
        doc["engines"] = entries
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="settings.yml 中的 engines 不是列表")

    for name, patch in changes.items():
        if not isinstance(name, str) or not name.strip():
            raise HTTPException(status_code=400, detail="引擎名不能为空")
        index = next(
            (i for i, e in enumerate(entries) if isinstance(e, dict) and e.get("name") == name),
            None,
        )
        if patch is None:
            if index is not None:
                entries.pop(index)
            continue
        if not isinstance(patch, dict):
            raise HTTPException(status_code=400, detail=f"{name} 的配置必须是对象或 null")
        extra = set(patch) - ENGINE_PATCH_KEYS
        if extra:
            raise HTTPException(status_code=400, detail=f"{name} 包含不支持的字段：{', '.join(sorted(extra))}")
        if "disabled" in patch and not isinstance(patch["disabled"], bool):
            raise HTTPException(status_code=400, detail=f"{name}.disabled 必须是布尔值")
        if "weight" in patch and patch["weight"] is not None:
            weight = patch["weight"]
            if not _is_number(weight) or not (0 <= float(weight) <= 100):
                raise HTTPException(status_code=400, detail=f"{name}.weight 必须是 0–100 的数字")
        if "timeout" in patch and patch["timeout"] is not None:
            timeout = patch["timeout"]
            if not _is_number(timeout) or not (0 < float(timeout) <= 120):
                raise HTTPException(status_code=400, detail=f"{name}.timeout 必须是 0–120 秒之间的数字")

        created = index is None
        if created:
            entry: dict[str, Any] = {"name": name}
            entries.append(entry)
        else:
            entry = entries[index]
        if "disabled" in patch:
            entry["disabled"] = patch["disabled"]
        if "weight" in patch:
            if patch["weight"] is None:
                entry.pop("weight", None)
            else:
                entry["weight"] = float(patch["weight"])
        if "timeout" in patch:
            if patch["timeout"] is None:
                entry.pop("timeout", None)
            else:
                entry["timeout"] = float(patch["timeout"])
        if created and set(entry) <= {"name"}:
            entries.pop()

    try:
        _validate(doc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _apply_document(doc, f"更新 {len(changes)} 个引擎的原生配置")


@app.put("/settings/raw", dependencies=[Depends(require_token)])
async def update_raw(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    raw = payload.get("yaml")
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(status_code=400, detail="yaml 不能为空")
    if len(raw.encode("utf-8")) > 512 * 1024:
        raise HTTPException(status_code=400, detail="settings.yml 过大（上限 512 KB）")
    note = payload.get("note")
    note = note.strip()[:120] if isinstance(note, str) and note.strip() else "编辑原始 settings.yml"
    old_text = _read_text()
    try:
        old_doc = _load_doc(old_text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    try:
        new_doc = _load_doc(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    restored = _restore_secrets(new_doc, old_doc)
    return await _apply_document(restored, note)


@app.get("/backups", dependencies=[Depends(require_token)])
async def list_backups() -> dict[str, Any]:
    _ensure_backup_dir()
    items = []
    for path in sorted(BACKUP_DIR.glob("*.yml"), key=lambda p: p.stat().st_mtime, reverse=True):
        stat = path.stat()
        items.append({
            "name": path.name,
            "size": stat.st_size,
            "created_at": stat.st_mtime,
        })
    return {"backups": items, "history": _read_history()}


@app.post("/backups", dependencies=[Depends(require_token)])
async def create_backup() -> dict[str, Any]:
    text = _read_text()
    name = _create_backup(text, "手动备份")
    return {"ok": True, "backup": name}


@app.post("/rollback", dependencies=[Depends(require_token)])
async def rollback(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    name = payload.get("name")
    if not isinstance(name, str) or not BACKUP_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="备份文件名无效")
    target = (BACKUP_DIR / name).resolve()
    if BACKUP_DIR.resolve() not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="备份文件不存在")
    try:
        doc = _load_doc(target.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"备份文件无效：{exc}") from exc
    try:
        _validate(doc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"备份文件未通过校验：{exc}") from exc
    return await _apply_document(doc, f"回滚至备份 {name}")
