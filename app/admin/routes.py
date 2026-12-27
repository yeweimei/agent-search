"""Admin panel API routes: authentication, tokens, search/read tests, egress."""

from __future__ import annotations

import logging
import os
import secrets
import time
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.admin.store import get_store
from app.egress_config import EgressConfigError, public_egress_config

logger = logging.getLogger("agentsearch.admin.routes")

COOKIE_NAME = "agentsearch_admin_session"
_STARTED_AT = time.time()
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_FAILURES = 8
_login_failures: dict[str, list[float]] = {}


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=512)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=8, max_length=512)


class TokenCreateRequest(BaseModel):
    name: str = Field(default="API token", max_length=80)


class TokenPatchRequest(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    enabled: bool | None = None


class SearchTestRequest(BaseModel):
    q: str = Field(min_length=1, max_length=500)
    count: int = Field(default=5, ge=1, le=50)
    engines: str | None = None
    mode: str | None = None
    domain: str | None = None
    exclude_domains: str | None = None
    fetch: bool = False


class ReadTestRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    max_chars: int | None = Field(default=None, ge=1, le=500000)
    skip_cache: bool = False


class EnginePreferencesRequest(BaseModel):
    engines: dict[str, bool] = Field(default_factory=dict)


router = APIRouter(prefix="/web/api", tags=["admin"])


def _client_ip(request: Request) -> str:
    # Admin panel is LAN-only; do not trust arbitrary X-Forwarded-For for limits.
    return request.client.host if request.client else "unknown"


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def _login_key(request: Request, username: str) -> str:
    return f"{_client_ip(request)}|{username.strip().lower()}"


def _login_blocked(key: str) -> bool:
    now = time.time()
    recent = [t for t in _login_failures.get(key, []) if now - t < _LOGIN_WINDOW_SECONDS]
    _login_failures[key] = recent
    return len(recent) >= _LOGIN_MAX_FAILURES


def _record_login_failure(key: str) -> None:
    now = time.time()
    recent = [t for t in _login_failures.get(key, []) if now - t < _LOGIN_WINDOW_SECONDS]
    recent.append(now)
    _login_failures[key] = recent


def clear_login_limits() -> None:
    _login_failures.clear()


def _public_token(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "token_prefix": row["token_prefix"],
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "last_used_at": row.get("last_used_at"),
        "usage_count": row.get("usage_count", 0),
        "revoked_at": row.get("revoked_at"),
        "token_origin": row.get("token_origin", "manual"),
    }


def _session_from_request(request: Request) -> dict | None:
    store = get_store()
    return store.get_session(request.cookies.get(COOKIE_NAME))


async def require_admin(request: Request) -> dict:
    session = _session_from_request(request)
    if session is None:
        raise HTTPException(status_code=401, detail="Admin authentication required")
    return session


def require_csrf(request: Request, session: dict) -> None:
    supplied = request.headers.get("x-csrf-token", "")
    if not supplied or not secrets.compare_digest(supplied, str(session.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


def _set_session_cookie(response: JSONResponse, request: Request, token: str, expires: float) -> None:
    max_age = max(1, int(expires - time.time()))
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=_is_https(request),
        samesite="strict",
        path="/web",
    )


@router.post("/auth/login")
async def login(request: Request, payload: LoginRequest) -> JSONResponse:
    key = _login_key(request, payload.username)
    if _login_blocked(key):
        raise HTTPException(status_code=429, detail="Too many failed login attempts; try again later")
    store = get_store()
    try:
        store.bootstrap_admin()
    except Exception:
        logger.exception("Admin bootstrap failed")
    if not store.verify_admin(payload.username, payload.password):
        _record_login_failure(key)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    _login_failures.pop(key, None)
    session = store.create_session(payload.username)
    response = JSONResponse(
        {
            "authenticated": True,
            "username": session["username"],
            "csrf_token": session["csrf_token"],
            "expires_at": session["expires_at"],
        }
    )
    _set_session_cookie(response, request, session["session_token"], session["expires_at"])
    return response


@router.get("/auth/session")
async def auth_session(request: Request) -> dict:
    session = _session_from_request(request)
    if session is None:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "username": session["username"],
        "csrf_token": session["csrf_token"],
        "expires_at": session["expires_at"],
    }


@router.post("/auth/logout")
async def logout(request: Request, session: dict = Depends(require_admin)) -> JSONResponse:
    require_csrf(request, session)
    get_store().delete_session(session.get("session_token"))
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(COOKIE_NAME, path="/web")
    return response


@router.post("/auth/password")
async def change_password(
    request: Request,
    payload: PasswordChangeRequest,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    store = get_store()
    if not store.change_admin_password(session["username"], payload.current_password, payload.new_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    store.delete_other_sessions(session["username"], session.get("session_token"))
    return {"ok": True}


@router.get("/overview")
async def overview(session: dict = Depends(require_admin)) -> dict:
    from app import main as api

    health: dict[str, Any]
    try:
        health_model = await api._readiness_status()
        health = health_model.model_dump() if hasattr(health_model, "model_dump") else dict(health_model)
    except Exception as exc:
        health = {"status": "unknown", "error": str(exc)[:300]}

    store = get_store()
    try:
        egress = public_egress_config(store.read_egress_config())
    except Exception as exc:
        egress = {"error": str(exc)[:300]}

    return {
        "service": "AgentSearch",
        "version": getattr(api, "VERSION", "unknown"),
        "uptime_seconds": round(time.time() - _STARTED_AT, 1),
        "health": health,
        "network_route": getattr(api, "NETWORK_ROUTE", "unknown"),
        "tokens": store.token_stats(),
        "egress": egress,
        "auth_required": store.auth_required() or bool(getattr(api, "_AUTH_TOKEN", "")),
    }


async def _engine_listing() -> dict:
    from app import main as api

    try:
        raw = await api._raw_searxng_engines()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to read engines: {exc}") from exc
    preferences = get_store().engine_preferences()
    items: list[dict] = []
    for engine in raw:
        item = engine.model_dump() if hasattr(engine, "model_dump") else dict(engine)
        key = api._engine_key(str(item.get("name", "")))
        searxng_enabled = bool(item.get("enabled", False))
        override = preferences.get(key)
        item["agentsearch_enabled"] = bool(searxng_enabled and override is not False)
        item["override"] = override
        item["configurable"] = searxng_enabled
        items.append(item)
    return {
        "engines": items,
        "summary": {
            "total": len(items),
            "enabled": sum(1 for item in items if item["agentsearch_enabled"]),
            "disabled_for_agentsearch": sum(
                1 for item in items if item["configurable"] and not item["agentsearch_enabled"]
            ),
            "disabled_in_searxng": sum(1 for item in items if not item["configurable"]),
        },
    }


@router.get("/engines")
async def engines(session: dict = Depends(require_admin)) -> dict:
    return await _engine_listing()


@router.put("/engines")
async def update_engines(
    request: Request,
    payload: EnginePreferencesRequest,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    if len(payload.engines) > 500:
        raise HTTPException(status_code=400, detail="Too many engine updates")
    from app import main as api

    try:
        raw = await api._raw_searxng_engines()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to read engines: {exc}") from exc
    by_key: dict[str, dict] = {}
    for engine in raw:
        item = engine.model_dump() if hasattr(engine, "model_dump") else dict(engine)
        by_key[api._engine_key(str(item.get("name", "")))] = item
        shortcut = str(item.get("shortcut", "")).strip()
        if shortcut:
            by_key[api._engine_key(shortcut)] = item

    updates: dict[str, bool] = {}
    errors: list[str] = []
    for name, enabled in payload.engines.items():
        item = by_key.get(api._engine_key(name))
        if item is None:
            errors.append(f"{name}: unknown engine")
            continue
        if enabled and not item.get("enabled", False):
            errors.append(f"{name}: disabled in SearXNG native settings")
            continue
        updates[str(item.get("name", ""))] = bool(enabled)
    if errors:
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid engine update", "errors": errors},
        )
    get_store().set_engine_preferences(updates)
    try:
        api.cache.clear()
    except Exception:
        pass
    return await _engine_listing()


@router.post("/engines/reset")
async def reset_engines(
    request: Request,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    from app import main as api

    get_store().clear_engine_preferences()
    try:
        api.cache.clear()
    except Exception:
        pass
    return await _engine_listing()


@router.get("/providers")
async def providers(session: dict = Depends(require_admin)) -> dict:
    from app import main as api

    try:
        return await api.providers_health()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to read provider health: {exc}") from exc


@router.post("/search-test")
async def search_test(
    request: Request,
    payload: SearchTestRequest,
    session: dict = Depends(require_admin),
) -> Any:
    require_csrf(request, session)
    from app import main as api

    return await api.search(
        q=payload.q,
        count=payload.count,
        engines=payload.engines,
        mode=payload.mode,
        domain=payload.domain,
        exclude_domains=payload.exclude_domains,
        fetch=payload.fetch,
    )


@router.post("/read-test")
async def read_test(
    request: Request,
    payload: ReadTestRequest,
    session: dict = Depends(require_admin),
) -> Any:
    require_csrf(request, session)
    from app import main as api

    return await api.read_url(
        url=payload.url,
        max_chars=payload.max_chars,
        skip_cache=payload.skip_cache,
    )


# ----------------------------------------------------------------- tokens
@router.get("/tokens")
async def list_tokens(session: dict = Depends(require_admin)) -> dict:
    store = get_store()
    return {"tokens": [_public_token(row) for row in store.list_tokens()], "stats": store.token_stats()}


@router.post("/tokens")
async def create_token(
    request: Request,
    payload: TokenCreateRequest,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    record = get_store().create_token(payload.name)
    result = _public_token(record)
    result["token"] = record["token"]
    return result


@router.patch("/tokens/{token_id}")
async def patch_token(
    request: Request,
    token_id: int,
    payload: TokenPatchRequest,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    store = get_store()
    row = store.get_token(token_id)
    if row is None or row.get("revoked_at") is not None:
        raise HTTPException(status_code=404, detail="Token not found")
    if payload.name is not None:
        row = store.rename_token(token_id, payload.name) or row
    if payload.enabled is not None:
        row = store.set_token_enabled(token_id, payload.enabled) or row
    return _public_token(row)


@router.post("/tokens/{token_id}/rotate")
async def rotate_token(
    request: Request,
    token_id: int,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    try:
        record = get_store().rotate_token(token_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    result = _public_token(record)
    result["token"] = record["token"]
    result["replaced_token_id"] = record.get("replaced_token_id")
    return result


@router.delete("/tokens/{token_id}")
async def delete_token(
    request: Request,
    token_id: int,
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    row = get_store().revoke_token(token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Token not found")
    return {"ok": True, "id": token_id}


# ------------------------------------------------------------------ egress
@router.get("/monitor/search")
async def search_monitor(session: dict = Depends(require_admin)) -> dict:
    """Read-only search runtime monitor snapshot for the admin panel (session auth only)."""
    from app import main as main_mod
    from app.custom_engines import custom_engines_status
    from app.rerank import is_rerank_available, rerank_base_url

    snap = await main_mod.query_db.get_monitor_snapshot(hours=24)
    try:
        health = await main_mod._readiness_status()
        searxng_ok = bool(health.searxng_available)
        c4_available = bool(health.crawl4ai_available)
        c4_status = health.crawl4ai_status
    except Exception:
        searxng_ok, c4_available, c4_status = False, False, "unreachable"
    proxy_cfg = public_egress_config(get_store().read_egress_config())
    return {
        **snap,
        "backends": {
            "searxng_ok": searxng_ok,
            "crawl4ai_available": c4_available,
            "crawl4ai_status": c4_status,
            "rerank_configured": bool(rerank_base_url()),
            "rerank_default_enabled": is_rerank_available(None),
            "proxy_enabled": bool(proxy_cfg.get("enabled")),
            "proxy_channels": proxy_cfg.get("channels") or {},
        },
        "custom_engines": custom_engines_status(),
        "providers": main_mod._provider_stats_snapshot(),
    }


@router.get("/proxy")
async def get_proxy(session: dict = Depends(require_admin)) -> dict:
    store = get_store()
    return public_egress_config(store.read_egress_config())


@router.put("/proxy")
async def update_proxy(
    request: Request,
    payload: dict = Body(...),
    session: dict = Depends(require_admin),
) -> dict:
    require_csrf(request, session)
    try:
        updated = get_store().update_egress_config(payload)
    except EgressConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid proxy configuration: {exc}") from exc
    return public_egress_config(updated)


@router.post("/proxy/test")
async def test_proxy(
    request: Request,
    payload: dict = Body(default={}),
    session: dict = Depends(require_admin),
) -> JSONResponse:
    require_csrf(request, session)
    channel = str((payload or {}).get("channel") or "search").strip().lower()
    if channel not in {"search", "api", "browser", "crawl"}:
        raise HTTPException(status_code=400, detail="channel must be search, api, browser, or crawl")
    test_url = str((payload or {}).get("url") or "https://www.google.com").strip()
    control_url = os.getenv("EGRESS_CONTROL_URL", "http://egress-proxy:8892").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=25.0, trust_env=False) as client:
            response = await client.post(
                f"{control_url}/test", json={"channel": channel, "url": test_url}
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Egress control unavailable: {exc}") from exc
    try:
        body = response.json()
    except Exception:
        body = {"ok": False, "detail": response.text[:500]}
    return JSONResponse(status_code=response.status_code, content=body)


# --------------------------------------------- SearXNG native settings (sidecar)
async def _searxng_ctl_request(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """Call the internal searxng-ctl sidecar; it owns settings.yml and restarts."""
    base_url = os.getenv("SEARXNG_CONTROL_URL", "").rstrip("/")
    token = os.getenv("SEARXNG_CONTROL_TOKEN", "")
    if not base_url:
        raise HTTPException(status_code=503, detail="SearXNG 配置服务未启用：缺少 SEARXNG_CONTROL_URL")
    if not token:
        raise HTTPException(status_code=503, detail="SearXNG 配置服务未启用：缺少 SEARXNG_CONTROL_TOKEN")
    timeout = httpx.Timeout(240.0, connect=5.0)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False) as client:
            response = await client.request(
                method, path, json=payload, headers={"X-Control-Token": token}
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"SearXNG 配置服务不可达：{exc}") from exc

    if response.status_code >= 400:
        detail: Any = None
        try:
            body = response.json()
            if isinstance(body, dict):
                detail = body.get("detail")
        except ValueError:
            detail = None
        if detail is None:
            detail = response.text[:300] or f"配置服务返回 HTTP {response.status_code}"
        status = response.status_code if response.status_code in {400, 401, 404, 409, 422, 502, 503} else 502
        raise HTTPException(status_code=status, detail=detail)
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="SearXNG 配置服务返回了无效 JSON") from exc


async def _json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return payload


@router.get("/searxng/settings")
async def searxng_settings(session: dict = Depends(require_admin)) -> Any:
    return await _searxng_ctl_request("GET", "/settings")


@router.put("/searxng/global")
async def searxng_update_global(request: Request, session: dict = Depends(require_admin)) -> Any:
    require_csrf(request, session)
    payload = await _json_object(request)
    if not payload:
        raise HTTPException(status_code=400, detail="没有需要更新的设置项")
    return await _searxng_ctl_request("PUT", "/settings/global", payload)


@router.put("/searxng/engines")
async def searxng_update_engines(request: Request, session: dict = Depends(require_admin)) -> Any:
    require_csrf(request, session)
    payload = await _json_object(request)
    changes = payload.get("engines")
    if not isinstance(changes, dict) or not changes:
        raise HTTPException(status_code=400, detail="engines 必须是非空对象：{引擎名: 补丁或 null}")
    return await _searxng_ctl_request("PUT", "/settings/engines", {"engines": changes})


@router.put("/searxng/raw")
async def searxng_update_raw(request: Request, session: dict = Depends(require_admin)) -> Any:
    require_csrf(request, session)
    payload = await _json_object(request)
    raw = payload.get("yaml")
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(status_code=400, detail="yaml 不能为空")
    body: dict[str, Any] = {"yaml": raw}
    if isinstance(payload.get("note"), str):
        body["note"] = payload["note"]
    return await _searxng_ctl_request("PUT", "/settings/raw", body)


@router.get("/searxng/backups")
async def searxng_backups(session: dict = Depends(require_admin)) -> Any:
    return await _searxng_ctl_request("GET", "/backups")


@router.post("/searxng/backups")
async def searxng_create_backup(request: Request, session: dict = Depends(require_admin)) -> Any:
    require_csrf(request, session)
    return await _searxng_ctl_request("POST", "/backups", {})


@router.post("/searxng/rollback")
async def searxng_rollback(request: Request, session: dict = Depends(require_admin)) -> Any:
    require_csrf(request, session)
    payload = await _json_object(request)
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(status_code=400, detail="备份文件名无效")
    return await _searxng_ctl_request("POST", "/rollback", {"name": name.strip()})
