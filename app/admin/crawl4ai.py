"""Crawl4AI integration for the AgentSearch admin panel.

Provides:
* Graphical settings persisted to Crawl4AI's mounted ``config.yml`` (which
  Crawl4AI's ``load_config()`` re-reads per request). Only whitelisted crawl /
  limit / rate-limit / webhook fields are editable; auth/security/server fields
  are never touched by the form.
* Session-authenticated, CSRF-protected reverse proxy to Crawl4AI's HTTP API
  with server-side ``CRAWL4AI_API_TOKEN`` injection (supports streaming).
* Same-origin HTML hosting for Crawl4AI's bundled Playground and Monitor
  dashboards, embedding a small fetch/XHR bridge so they work in an iframe under
  ``/web`` (including behind a reverse proxy) without exposing the token to JS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import yaml
from fastapi import APIRouter, Body, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.background import BackgroundTask

from app.admin.routes import require_admin, require_csrf, _session_from_request

logger = logging.getLogger("agentsearch.admin.crawl4ai")

api_router = APIRouter(prefix="/web/api/crawl4ai", tags=["crawl4ai-admin"])
ui_router = APIRouter(prefix="/web/crawl4ai", tags=["crawl4ai-ui"])

_CONFIG_LOCK = threading.Lock()

ALLOWED_UPSTREAM_PREFIXES = frozenset({
    "crawl", "md", "html", "screenshot", "pdf", "execute_js", "llm", "ask",
    "token", "config", "monitor", "static", "artifacts", "schema", "hooks",
    "task", "metrics", "health",
})

# Fields exposed as graphical controls. Key -> (kind, extra)
# Special pair keys `*.base_delay_min` / `*.base_delay_max` map to [min, max].
FIELD_SPECS: dict[str, tuple] = {
    # limits
    "limits.max_body_bytes": ("int", 1024, 104_857_600),
    "limits.max_pages": ("int", 0, 10000),
    "limits.max_depth": ("int", 0, 50),
    "limits.wall_clock_s": ("int", 0, 86400),
    "limits.queue.maxsize": ("int", 0, 100000),
    "limits.queue.workers": ("int", 1, 64),
    "limits.queue.per_principal": ("int", 0, 10000),
    # rate_limiting
    "rate_limiting.enabled": ("bool",),
    "rate_limiting.default_limit": ("limit",),
    # redis
    "redis.task_ttl_seconds": ("int", 0, 31_536_000),
    # llm
    "llm.provider": ("str", 1, 120),
    # logging
    "logging.level": ("choice", {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}),
    # crawler
    "crawler.base_config.simulate_user": ("bool",),
    "crawler.memory_threshold_percent": ("float", 1.0, 100.0),
    "crawler.rate_limiter.enabled": ("bool",),
    "crawler.rate_limiter.base_delay_min": ("float", 0.0, 60.0),
    "crawler.rate_limiter.base_delay_max": ("float", 0.0, 60.0),
    "crawler.timeouts.stream_init": ("float", 1.0, 600.0),
    "crawler.timeouts.batch_process": ("float", 5.0, 3600.0),
    "crawler.pool.max_pages": ("int", 1, 500),
    "crawler.pool.idle_ttl_sec": ("int", 0, 86400),
    "crawler.pool.max_pages_before_recycle": ("int", 0, 100000),
    "crawler.browser.kwargs.headless": ("bool",),
    "crawler.browser.kwargs.text_mode": ("bool",),
    # webhooks
    "webhooks.enabled": ("bool",),
    "webhooks.retry.max_attempts": ("int", 0, 20),
    "webhooks.retry.initial_delay_ms": ("int", 0, 600_000),
    "webhooks.retry.max_delay_ms": ("int", 0, 3_600_000),
    "webhooks.retry.timeout_ms": ("int", 1000, 600_000),
}


def _config_dir() -> Path:
    return Path(os.getenv("CRAWL4AI_CONFIG_DIR", "/config-c4"))


def _config_file() -> Path:
    return _config_dir() / "config.yml"


def _base_url() -> str:
    return os.getenv("CRAWL4AI_BASE_URL", "http://crawl4ai:11235").strip().rstrip("/")


def _api_token() -> str:
    return os.getenv("CRAWL4AI_API_TOKEN", "").strip()


def _http_client(**kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(**kwargs)


def _ws_connect(uri: str, token: str = ""):
    import websockets
    kwargs: dict[str, Any] = {"open_timeout": 10, "close_timeout": 5, "proxy": None, "max_size": 4 * 1024 * 1024}
    if token:
        kwargs["additional_headers"] = {"Authorization": f"Bearer {token}"}
    try:
        return websockets.connect(uri, **kwargs)
    except TypeError:
        kwargs.pop("proxy", None)
        return websockets.connect(uri, **kwargs)


def _nested_get(data: dict, dotted: str, default: Any = None) -> Any:
    cur: Any = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _nested_set(data: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _validate_field(key: str, value: Any) -> Any:
    spec = FIELD_SPECS.get(key)
    if spec is None:
        raise ValueError(f"不支持的配置项: {key}")
    kind = spec[0]
    if kind == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError(f"{key} 必须是布尔值")
    if kind in {"int", "float"}:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} 必须是数字")
        if kind == "int" and int(value) != value:
            raise ValueError(f"{key} 必须是整数")
        out = int(value) if kind == "int" else float(value)
        if out < spec[1] or out > spec[2]:
            raise ValueError(f"{key} 超出允许范围 ({spec[1]} ~ {spec[2]})")
        return out
    if kind == "str":
        text = str(value or "").strip()
        if len(text) < spec[1] or len(text) > spec[2]:
            raise ValueError(f"{key} 长度需为 {spec[1]}~{spec[2]}")
        return text
    if kind == "limit":
        text = str(value or "").strip().lower()
        if not re.fullmatch(r"\d+/(second|minute|hour|day|s|sec|min|h|m)", text):
            raise ValueError("rate_limiting.default_limit 格式应类似 1000/minute")
        return text
    if kind == "choice":
        text = str(value or "").strip().upper()
        if text not in spec[1]:
            raise ValueError(f"{key} 必须是 {sorted(spec[1])} 之一")
        return text
    raise ValueError(f"未知字段类型: {key}")


def _extract_settings(cfg: dict) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in FIELD_SPECS:
        if key == "crawler.rate_limiter.base_delay_min":
            delay = _nested_get(cfg, "crawler.rate_limiter.base_delay", [1.0, 2.0])
            out[key] = float(delay[0]) if isinstance(delay, list) and delay else 1.0
        elif key == "crawler.rate_limiter.base_delay_max":
            delay = _nested_get(cfg, "crawler.rate_limiter.base_delay", [1.0, 2.0])
            out[key] = float(delay[1]) if isinstance(delay, list) and len(delay) > 1 else 2.0
        else:
            out[key] = _nested_get(cfg, key)
    return out


def _write_in_place(path: Path, text: str) -> None:
    """Overwrite an existing file's content without replacing its inode.

    Single-file bind mounts cannot be replaced via ``os.replace``; in-place write
    keeps the mounted inode shared with the Crawl4AI container.
    """
    data = text.encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_TRUNC)
    try:
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            written += max(n, 1)
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _ensure_seeds_locked() -> None:
    p = _config_file()
    d = p.parent
    if not d.exists() or not p.exists():
        raise HTTPException(
            status_code=503,
            detail=f"Crawl4AI 配置文件目录未就绪（{p}）。请确认 compose 已挂载 crawl4ai-config 目录。",
        )
    bak = d / "config.yml.bak"
    ini = d / "config.yml.initial"
    if not bak.exists():
        _atomic_write(bak, p.read_text(encoding="utf-8"))
    if not ini.exists():
        _atomic_write(ini, p.read_text(encoding="utf-8"))


def read_c4_config_sync() -> dict:
    with _CONFIG_LOCK:
        _ensure_seeds_locked()
        raw = _config_file().read_text(encoding="utf-8")
        cfg = yaml.safe_load(raw) or {}
        if not isinstance(cfg, dict):
            raise HTTPException(status_code=500, detail="Crawl4AI config.yml 顶层不是 YAML 对象")
        d = _config_dir()
        return {
            "settings": _extract_settings(cfg),
            "has_backup": (d / "config.yml.bak").exists(),
            "has_initial": (d / "config.yml.initial").exists(),
            "note": "保存后立即写入共享 config.yml；Crawl4AI 每次请求重新加载配置（无头模式、浏览器池容量等池参数对新建浏览器实例生效）。",
        }


def update_c4_config_sync(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="配置必须是 JSON 对象")
    incoming = payload.get("settings") if isinstance(payload.get("settings"), dict) else payload
    if not incoming:
        raise HTTPException(status_code=400, detail="没有需要保存的配置项")
    unknown = [k for k in incoming if k not in FIELD_SPECS]
    if unknown:
        raise HTTPException(status_code=400, detail=f"包含不允许修改的配置项: {', '.join(sorted(unknown)[:5])}")

    with _CONFIG_LOCK:
        _ensure_seeds_locked()
        p = _config_file()
        try:
            cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise HTTPException(status_code=500, detail=f"当前 config.yml 解析失败: {exc}") from exc

        validated: dict[str, Any] = {}
        try:
            for k, v in incoming.items():
                validated[k] = _validate_field(k, v)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        for key, val in validated.items():
            if key == "crawler.rate_limiter.base_delay_min" or key == "crawler.rate_limiter.base_delay_max":
                continue
            _nested_set(cfg, key, val)

        lo = float(validated.get("crawler.rate_limiter.base_delay_min", _nested_get(cfg, "crawler.rate_limiter.base_delay", [1.0])[0]))
        hi = float(validated.get("crawler.rate_limiter.base_delay_max", _nested_get(cfg, "crawler.rate_limiter.base_delay", [1.0, 2.0])[1]))
        if lo > hi:
            raise HTTPException(status_code=400, detail="基础延时最小值不能大于最大值")
        if "crawler.rate_limiter.base_delay_min" in validated or "crawler.rate_limiter.base_delay_max" in validated:
            _nested_set(cfg, "crawler.rate_limiter.base_delay", [lo, hi])

        text_out = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=False)
        # Parse round-trip check before touching the live file.
        yaml.safe_load(text_out)

        # Save previous content for one-click undo.
        old_text = p.read_text(encoding="utf-8")
        _atomic_write(p.parent / "config.yml.bak", old_text)
        try:
            _write_in_place(p, text_out)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"写入 config.yml 失败: {exc}") from exc

    return read_c4_config_sync()


def restore_c4_config_sync(target: str) -> dict:
    name = "config.yml.bak" if target == "bak" else "config.yml.initial" if target == "initial" else None
    if name is None:
        raise HTTPException(status_code=400, detail="target 只能是 bak 或 initial")
    with _CONFIG_LOCK:
        _ensure_seeds_locked()
        src = _config_dir() / name
        if not src.exists():
            raise HTTPException(status_code=404, detail="找不到可恢复的备份文件")
        text = src.read_text(encoding="utf-8")
        yaml.safe_load(text)
        p = _config_file()
        current = p.read_text(encoding="utf-8")
        if current != text:
            _atomic_write(p.parent / "config.yml.bak" if target == "initial" else p.parent / "config.yml.pre-restore", current)
        _write_in_place(p, text)
    return read_c4_config_sync()


def _shim_script(csrf_token: str) -> str:
    csrf_js = json.dumps(csrf_token)
    return (
        "<script>(function(){\n"
        "try { sessionStorage.setItem('crawl4ai_token', 'agentsearch-admin-managed'); } catch (_) {}\n"
        f"const PREFIX = '/web/api/crawl4ai/upstream';\n"
        f"const CSRF = {csrf_js};\n"
        "const ROOTS = ['crawl','md','html','screenshot','pdf','execute_js','llm','ask','token','config','monitor','static','artifacts','schema','hooks','task','metrics','health'];\n"
        "const NATIVE = window.fetch.bind(window);\n"
        "function isApiPath(p){\n"
        "  if (typeof p !== 'string' || !p.startsWith('/') || p.startsWith('/web/')) return false;\n"
        "  const seg = p.split('/')[1] || '';\n"
        "  return ROOTS.indexOf(seg) !== -1;\n"
        "}\n"
        "function wrap(input, init){\n"
        "  let raw = typeof input === 'string' ? input : (input instanceof URL ? input.href : (input && input.url) || '');\n"
        "  let u;\n"
        "  try { u = new URL(raw, window.location.origin); } catch (_) { return null; }\n"
        "  let path = u.pathname;\n"
        "  if (!isApiPath(path) && raw.indexOf('/') !== 0) {\n"
        "    const cand = '/' + raw.split('?')[0];\n"
        "    if (isApiPath(cand)) path = cand;\n"
        "  }\n"
        "  if (!isApiPath(path)) return null;\n"
        "  const baseHeaders = (input instanceof Request) ? input.headers : undefined;\n"
        "  const h = new Headers(baseHeaders);\n"
        "  if (init && init.headers) { new Headers(init.headers).forEach((v, k) => h.set(k, v)); }\n"
        "  h.set('Authorization', 'Bearer agentsearch-managed');\n"
        "  const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();\n"
        "  if (method !== 'GET' && method !== 'HEAD') h.set('X-CSRF-Token', CSRF);\n"
        "  const nextInit = Object.assign({}, init || {}, { headers: h });\n"
        "  const target = PREFIX + path + (u.search || '') + (u.hash || '');\n"
        "  return NATIVE(target, nextInit);\n"
        "}\n"
        "window.fetch = function(input, init){\n"
        "  const r = wrap(input, init);\n"
        "  return r !== null ? r : NATIVE(input, init);\n"
        "};\n"
        "const origOpen = XMLHttpRequest.prototype.open;\n"
        "XMLHttpRequest.prototype.open = function(method, url){\n"
        "  let path = String(url || '');\n"
        "  try { const u = new URL(path, window.location.origin); if (u.origin === window.location.origin && isApiPath(u.pathname)) path = PREFIX + u.pathname + u.search; } catch (_) {}\n"
        "  this.__c4Managed = path.indexOf(PREFIX) === 0;\n"
        "  return origOpen.apply(this, [method, path].concat(Array.prototype.slice.call(arguments, 2)));\n"
        "};\n"
        "const origSet = XMLHttpRequest.prototype.setRequestHeader;\n"
        "XMLHttpRequest.prototype.setRequestHeader = function(k, v){\n"
        "  if (this.__c4Managed && k.toLowerCase() === 'authorization') return origSet.call(this, k, 'Bearer agentsearch-managed');\n"
        "  if (this.__c4Managed && k.toLowerCase() === 'x-csrf-token') return;\n"
        "  return origSet.apply(this, arguments);\n"
        "};\n"
        "const origSend = XMLHttpRequest.prototype.send;\n"
        "XMLHttpRequest.prototype.send = function(body){ if (this.__c4Managed) { try { this.setRequestHeader('X-CSRF-Token', CSRF); } catch (_) {} } return origSend.call(this, body); };\n"
        "const OrigWS = window.WebSocket;\n"
"window.WebSocket = function(url, protocols){\n"
"  let s = String(url || '');\n"
"  try { const u = new URL(s, window.location.origin); if ((u.protocol === 'ws:' || u.protocol === 'wss:') && u.pathname === '/monitor/ws') { const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'; s = proto + '//' + window.location.host + '/web/crawl4ai/ws'; } } catch (_) {}\n"
"  return protocols !== undefined ? new OrigWS(s, protocols) : new OrigWS(s);\n"
"};\n"
"window.WebSocket.prototype = OrigWS.prototype;\n"
"})();</script>"
    )


# ------------------------------------------------------------------ API routes
@api_router.get("/status")
async def c4_status(session: dict = Depends(require_admin)) -> dict:
    base = _base_url()
    healthy = False
    detail = ""
    health_body: Any = None
    try:
        async with _http_client(timeout=5.0, trust_env=False) as client:
            resp = await client.get(f"{base}/health")
            healthy = resp.status_code == 200
            detail = f"HTTP {resp.status_code}"
            try:
                health_body = resp.json()
            except Exception:
                health_body = resp.text[:200]
    except Exception as exc:
        detail = f"{type(exc).__name__}: {str(exc)[:120]}"
    return {
        "healthy": healthy,
        "detail": detail,
        "health": health_body,
        "token_configured": bool(_api_token()),
        "internal_url": base,
        "config_dir": str(_config_dir()),
    }


@api_router.get("/config")
async def c4_get_config(session: dict = Depends(require_admin)) -> dict:
    return read_c4_config_sync()


@api_router.put("/config")
async def c4_put_config(request: Request, payload: dict = Body(...), session: dict = Depends(require_admin)) -> dict:
    require_csrf(request, session)
    return update_c4_config_sync(payload)


@api_router.post("/config/restore")
async def c4_restore_config(request: Request, payload: dict = Body(default={}), session: dict = Depends(require_admin)) -> dict:
    require_csrf(request, session)
    target = str((payload or {}).get("target") or "bak").strip().lower()
    return restore_c4_config_sync(target)


@api_router.api_route("/upstream/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
async def c4_upstream_proxy(path: str, request: Request, session: dict = Depends(require_admin)):
    if request.method not in {"GET", "HEAD"}:
        require_csrf(request, session)

    raw_path = path.split("?", 1)[0]
    clean = raw_path.strip("/")
    if not clean or ".." in clean.split("/") or "\\" in clean:
        raise HTTPException(status_code=400, detail="非法的上游路径")
    if clean.split("/")[0] not in ALLOWED_UPSTREAM_PREFIXES:
        raise HTTPException(status_code=403, detail=f"路径 {clean.split('/')[0]} 不在允许转发范围内")

    token = _api_token()
    if not token:
        raise HTTPException(status_code=503, detail="API 容器未配置 CRAWL4AI_API_TOKEN 环境变量")

    body = await request.body()
    if len(body) > 12 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="请求体过大")

    base = _base_url()
    query = request.url.query
    upstream_url = f"{base}/{clean}" + (f"?{query}" if query else "")

    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    for h in ("content-type", "accept", "cache-control"):
        val = request.headers.get(h)
        if val:
            headers[h] = val

    client = _http_client(timeout=httpx.Timeout(180.0, connect=10.0), trust_env=False)
    try:
        req = client.build_request(request.method, upstream_url, content=body if body else None, headers=headers)
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Crawl4AI 不可达: {type(exc).__name__}: {str(exc)[:120]}") from exc

    resp_headers: dict[str, str] = {}
    for k, v in resp.headers.items():
        if k.lower() in {"content-type", "cache-control", "content-disposition", "x-request-id"}:
            resp_headers[k] = v

    async def _close():
        try:
            await resp.aclose()
        finally:
            await client.aclose()

    return StreamingResponse(
        resp.aiter_bytes(),
        status_code=resp.status_code,
        headers=resp_headers,
        background=BackgroundTask(_close),
    )


# ------------------------------------------------------------------- UI routes
@ui_router.get("/page/{kind}", include_in_schema=False)
async def c4_ui_page(kind: str, session: dict = Depends(require_admin)):
    if kind not in {"playground", "dashboard"}:
        raise HTTPException(status_code=404, detail="Unknown Crawl4AI UI page")

    base = _base_url()
    upstream_path = "/playground/" if kind == "playground" else "/dashboard/"
    headers = {"Authorization": f"Bearer {_api_token()}"} if _api_token() else {}
    try:
        async with _http_client(timeout=15.0, trust_env=False, follow_redirects=True) as client:
            resp = await client.get(f"{base}{upstream_path}", headers=headers)
            resp.raise_for_status()
            html = resp.text
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"无法加载 Crawl4AI 控制台页面: {type(exc).__name__}: {str(exc)[:120]}") from exc

    # Point internal links and static logo at our session-authenticated routes.
    html = html.replace('href="/playground"', 'href="/web/crawl4ai/page/playground"')
    html = html.replace('href="/dashboard"', 'href="/web/crawl4ai/page/dashboard"')
    html = html.replace('src="/static/', 'src="/web/api/crawl4ai/upstream/static/')
    html = html.replace('href="/static/', 'href="/web/api/crawl4ai/upstream/static/')

    shim = _shim_script(str(session.get("csrf_token") or ""))
    if re.search(r"<head[^>]*>", html, flags=re.IGNORECASE):
        html = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + shim, html, count=1, flags=re.IGNORECASE)
    else:
        html = shim + html

    return HTMLResponse(
        content=html,
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Frame-Options": "SAMEORIGIN",
            "Content-Security-Policy": "frame-ancestors 'self'",
        },
    )



@ui_router.websocket("/ws")
async def c4_ws_bridge(websocket: WebSocket) -> None:
    """Same-origin WebSocket bridge for the Monitor dashboard live feed."""
    session = _session_from_request(websocket)
    if session is None:
        await websocket.close(code=4401)
        return
    token = _api_token()
    if not token:
        await websocket.close(code=1011)
        return
    await websocket.accept()

    ws_base = re.sub(r"^http", "ws", _base_url(), count=1)
    upstream_uri = f"{ws_base}/monitor/ws"

    try:
        async with _ws_connect(upstream_uri, token) as upstream:
            async def _to_upstream() -> None:
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        try:
                            await upstream.close()
                        except Exception:
                            pass
                        return
                    data = msg.get("text")
                    if data is None and msg.get("bytes") is not None:
                        data = msg["bytes"]
                    if data is not None:
                        await upstream.send(data)

            async def _to_client() -> None:
                while True:
                    data = await upstream.recv()
                    if isinstance(data, bytes):
                        await websocket.send_bytes(data)
                    else:
                        await websocket.send_text(data)

            tasks = [asyncio.create_task(_to_upstream()), asyncio.create_task(_to_client())]
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
    except Exception:
        pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
