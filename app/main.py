"""AgentSearch v2.0 — Unified Information Tool

Search, read, extract, and adapt. One API for all information needs.

Endpoints:
  /search          — Multi-engine web search (deduplicated, scored)
  /search/strategy — Named engine strategy search
  /search/extract  — Search + extract content via kill chain
  /search/deep     — Multi-query fusion search
  /search/jobs     — Job board search
  /search/policy   — Policy/regulatory search
  /search/sources  — Primary source discovery
  /search/sources/institutions — List source registry institutions
  /search/stats    — Query statistics
  /read            — Kill chain content extraction (single URL)
  /read/batch      — Kill chain batch extraction (multiple URLs)
  /news            — Structured multi-source news
  /adapt/report    — Report fetch failures
  /adapt/stats     — View adaptation metrics
  /adapt/evolve    — Trigger self-improvement analysis
  /health          — Health check
  /engines         — List available search engines
"""

from __future__ import annotations

import os
import re
import time
import asyncio
import secrets
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, Literal
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

from app.admin.routes import router as admin_router
from app.admin.store import get_store
from app.mcp_http import mcp_http_app
from app.cache import Cache
from app.content_cache import ContentCache
from app.dedup import deduplicate_with_scoring
from app.scholarly import rank_academic
from app.killchain import kill_chain, kill_chain_batch
from app.query_expansion import generate_query_variations
from app.evolver import Evolver
from app.fetch_security import SafeAsyncHTTPTransport
from app.source_tracer import trace_sources, get_institution_registry
from app.database import query_db
from app.search_providers import browser_discovery_available, provider_by_name, providers_catalog
from app.custom_engines import (
    AUTO_POOL_CUSTOM_ENGINES,
    CUSTOM_ENGINE_NAMES,
    CUSTOM_ENGINE_SPECS,
    query_custom_engine,
)
from app import search_providers as _search_providers_mod
from app.rerank import apply_rerank, is_rerank_available, recall_size_for
from app.crawl_client import check_crawl4ai, crawl_pages, crawl_site, is_crawl4ai_configured
from app.domain_trust import evaluate_trust
from app.egress_config import public_egress_config
from app.killchain import is_safe_url
from app.models import (
    CrawlSiteRequest,    AdaptReportRequest,
    AdaptStatsResponse,
    BatchReadRequest,
    BatchReadResponse,
    BrowserFetchResponse,
    EngineInfo,
    EvolveResponse,
    HealthResponse,
    JobResult,
    JobSearchResponse,
    NewsResponse,
    NewsResult,
    ReadResponse,
    SearchMeta,
    SearchResponse,
    SearchResult,
    SearchStats,
    TrustInfo,
)

import logging

SEARXNG_URL = os.getenv("SEARXNG_URL", "http://searxng:8080")
CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))
VERSION = "2.0.0"
HEALTHCHECK_QUERY = os.getenv("HEALTHCHECK_QUERY", "python programming language")
HEALTHCHECK_ENGINES = os.getenv("HEALTHCHECK_ENGINES", "github")
HEALTHCHECK_SEARCH_TIMEOUT = float(os.getenv("HEALTHCHECK_SEARCH_TIMEOUT", "15"))
NETWORK_ROUTE = os.getenv("NETWORK_ROUTE", "direct")
SQLITE_MAINTENANCE_INTERVAL_SECONDS = max(1, int(os.getenv("SQLITE_MAINTENANCE_INTERVAL_SECONDS", "3600")))

# Request logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("agentsearch")


def _safe_log_value(value: object, limit: int = 200) -> str:
    text = str(value).replace("\r", "\\r").replace("\n", "\\n")
    return text[:limit]


cache = Cache(ttl=CACHE_TTL)
content_cache: ContentCache | None = None
evolver: Evolver | None = None
http_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage async HTTP client and cache lifecycle."""
    global http_client, content_cache, evolver
    created_http_client = http_client is None
    if http_client is None:
        searxng = urlparse(SEARXNG_URL)
        proxy = os.getenv("FETCH_PROXY_URL") or None
        # Ambient proxy/NO_PROXY settings must never disable DNS pinning.
        # Only the explicitly configured validating gateway may proxy fetches.
        # The configured SearXNG origin remains reachable on the internal net.
        transport = SafeAsyncHTTPTransport(
            allowed_hostnames=[searxng.hostname or ""],
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
            trust_env=False,
        )
        http_client = httpx.AsyncClient(
            timeout=30.0, trust_env=False, proxy=proxy, transport=transport,
            mounts={f"{searxng.scheme}://{searxng.netloc}": transport} if proxy else None,
        )
    if content_cache is None:
        content_cache = ContentCache()
    if evolver is None:
        evolver = Evolver()
    try:
        get_store().bootstrap(static_token=_AUTH_TOKEN)
    except Exception as exc:
        logger.error("Admin bootstrap failed: %s", exc)

    maintenance_lock = threading.Lock()

    def _run_sqlite_maintenance() -> None:
        if not maintenance_lock.acquire(blocking=False):
            logger.debug("Skipping SQLite maintenance because previous pass is still running")
            return
        try:
            assert content_cache is not None
            cache_result = content_cache.maintain()
            query_result = query_db.maintain()
            deleted = cache_result["deleted_rows"] + query_result["deleted_rows"]
            if deleted > 0 or cache_result["vacuumed"] or query_result["vacuumed"]:
                logger.info(
                    "SQLite maintenance deleted %s rows "
                    "(expired_content_cache=%s, old_fetch_logs=%s, old_query_logs=%s, vacuumed=%s)",
                    deleted,
                    cache_result["expired_content_cache"],
                    cache_result["old_fetch_logs"],
                    query_result["old_query_logs"],
                    cache_result["vacuumed"] or query_result["vacuumed"],
                )
        except Exception as exc:
            logger.debug("SQLite maintenance failed: %s", exc)
        finally:
            maintenance_lock.release()

    # Periodic SQLite maintenance: cache expiry, log retention, and optimize.
    async def _maintenance_loop():
        while True:
            await asyncio.sleep(SQLITE_MAINTENANCE_INTERVAL_SECONDS)
            threading.Thread(
                target=_run_sqlite_maintenance,
                name="agentsearch-sqlite-maintenance",
                daemon=True,
            ).start()

    maintenance_task = asyncio.create_task(_maintenance_loop())

    mcp_manager = mcp_http_app.start()
    try:
        async with mcp_manager.run():
            yield
    finally:
        mcp_http_app.stop()
        maintenance_task.cancel()
        if created_http_client and hasattr(http_client, "aclose"):
            await http_client.aclose()


app = FastAPI(
    title="AgentSearch",
    description="Unified information tool. Search, read, extract, adapt.",
    version=VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost", "http://127.0.0.1"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Rate Limiting ---

_rate_store: dict[str, list[float]] = defaultdict(list)
_RATE_MAX_IPS = 500
RATE_LIMIT_RPM = int(os.getenv("RATE_LIMIT", "60"))

# Global circuit breaker — hard cap on total requests per minute across ALL IPs
# Prevents runaway automation from overwhelming SearXNG or external sources
_GLOBAL_RATE_LIMIT = int(os.getenv("GLOBAL_RATE_LIMIT", "300"))  # 300 req/min global
_global_timestamps: list[float] = []


# Bearer token auth — set AGENT_SEARCH_TOKEN env var to enable
_AUTH_TOKEN = os.getenv("AGENT_SEARCH_TOKEN", "")


@app.middleware("http")
async def auth_middleware(request, call_next):
    """Bearer token auth for APIs; admin UI uses its own session auth."""
    path = request.url.path
    if path in {"/health", "/live", "/ready"} or path == "/web" or path.startswith("/web/"):
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    supplied = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    store = None
    try:
        store = get_store()
        required = bool(_AUTH_TOKEN) or store.auth_required()
    except Exception as exc:
        logger.warning("Token store unavailable; using static token only: %s", exc)
        required = bool(_AUTH_TOKEN)

    if not required:
        return await call_next(request)

    valid = False
    if supplied:
        if store is None:
            valid = bool(_AUTH_TOKEN) and secrets.compare_digest(supplied, _AUTH_TOKEN)
        elif _AUTH_TOKEN and secrets.compare_digest(supplied, _AUTH_TOKEN):
            # Once the legacy token is bootstrapped into the store, the store's
            # enabled/revoked state is authoritative; before that, env token is accepted.
            legacy_row = store.find_token_by_value(supplied)
            valid = True if legacy_row is None else store.verify_token(supplied) is not None
        else:
            valid = store.verify_token(supplied) is not None

    if not valid:
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


@app.middleware("http")
async def rate_limit_middleware(request, call_next):
    """Per-IP + global rate limiter with memory bounds and request logging."""
    global _global_timestamps
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()

    path = request.url.path
    query = str(request.query_params) if request.query_params else ""
    logger.info(
        "%s %s %s %s",
        _safe_log_value(client_ip),
        _safe_log_value(request.method),
        _safe_log_value(path),
        _safe_log_value(query),
    )

    # Liveness and the LAN-only admin UI have their own limits/auth.
    if path == "/live" or path == "/web" or path.startswith("/web/"):
        return await call_next(request)

    # Global circuit breaker — protect SearXNG and external sources
    _global_timestamps = [t for t in _global_timestamps if now - t < 60]
    if len(_global_timestamps) >= _GLOBAL_RATE_LIMIT:
        logger.warning("GLOBAL rate limit hit (%s/min)", _GLOBAL_RATE_LIMIT)
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=429,
            content={"detail": "Global rate limit exceeded — try again shortly"},
        )
    _global_timestamps.append(now)

    # Per-IP rate limiting
    if len(_rate_store) > _RATE_MAX_IPS:
        stale = [ip for ip, ts in _rate_store.items() if not ts or now - max(ts) > 120]
        for ip in stale:
            del _rate_store[ip]
        if len(_rate_store) > _RATE_MAX_IPS:
            sorted_ips = sorted(_rate_store, key=lambda ip: max(_rate_store[ip]) if _rate_store[ip] else 0)
            for ip in sorted_ips[: len(sorted_ips) // 2]:
                del _rate_store[ip]

    _rate_store[client_ip] = [t for t in _rate_store[client_ip] if now - t < 60]
    if len(_rate_store[client_ip]) >= RATE_LIMIT_RPM:
        logger.warning("Rate limited: %s", _safe_log_value(client_ip))
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded"})
    _rate_store[client_ip].append(now)
    return await call_next(request)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@dataclass
class SearxngQueryResponse:
    """SearXNG response plus diagnostics that should survive API shaping."""

    results: list[dict]
    upstream_status: str = "ok"
    upstream_errors: list[str] | None = None
    unresponsive_engines: list[str] | None = None
    response_time_ms: float = 0.0

    def __post_init__(self) -> None:
        if self.upstream_errors is None:
            self.upstream_errors = []
        if self.unresponsive_engines is None:
            self.unresponsive_engines = []


@dataclass
class ProviderAttemptStats:
    """Rolling in-memory provider telemetry from real search attempts."""

    source: str
    name: str
    attempts: int = 0
    successes: int = 0
    degraded: int = 0
    errors: int = 0
    empty: int = 0
    total_raw_results: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    last_status: str = "unknown"
    last_error: str | None = None
    last_attempt_at: float | None = None
    last_success_at: float | None = None


_provider_attempt_stats: dict[str, ProviderAttemptStats] = {}
_PROVIDER_LATENCY_WINDOW = 200


@dataclass(frozen=True)
class EngineDescriptor:
    """Enabled SearXNG engine metadata used to validate engine requests."""

    name: str
    shortcut: str
    categories: list[str]


@dataclass(frozen=True)
class EngineSelection:
    """Resolved engine request safe to pass to SearXNG."""

    value: str
    engines: list[EngineDescriptor]


@dataclass(frozen=True)
class SearchStrategyPack:
    """A strategy source: either a SearXNG engine pack or a direct provider."""

    source: str
    engines: tuple[str, ...] = ()
    provider: str | None = None
    categories: str | None = None
    label: str | None = None


def _searxng_pack(*engines: str, categories: str | None = None) -> SearchStrategyPack:
    return SearchStrategyPack(source="searxng", engines=engines, categories=categories)


def _provider_pack(provider: str, label: str | None = None) -> SearchStrategyPack:
    return SearchStrategyPack(source="provider", provider=provider, label=label or provider)


_PROVIDER_PREF_KEYS: dict[str, set[str]] = {
    "wikipedia": {"wikipedia"},
    "wikidata": {"wikidata"},
    "hackernews": {"hackernews"},
    "github": {"github"},
    "mdn": {"mdn"},
    "docker_hub": {"docker hub"},
    "pypi": {"pypi"},
    "arxiv": {"arxiv"},
    "crossref": {"crossref"},
    "openalex": {"openalex"},
    "semantic_scholar": {"semantic scholar"},
}

SEARCH_STRATEGY_MODES: dict[str, tuple[SearchStrategyPack, ...]] = {
    "general": (
        _searxng_pack("duckduckgo", "brave", "bing"),
        _provider_pack("browser"),
        _provider_pack("wikipedia", "wikipedia"),
        _provider_pack("wikidata", "wikidata"),
        _provider_pack("hackernews", "hackernews"),
    ),
    "browser": (_provider_pack("browser"),),
    "code": (
        _provider_pack("github", "github"),
        _provider_pack("mdn", "mdn"),
        _provider_pack("docker_hub", "docker hub"),
        _provider_pack("pypi", "pypi"),
    ),
    "academic": (
        _provider_pack("arxiv", "arxiv"),
        _provider_pack("crossref", "crossref"),
        _provider_pack("openalex", "openalex"),
        _provider_pack("semantic_scholar", "semantic scholar"),
    ),
    "news": (
        _searxng_pack("reuters", "bing news", "duckduckgo news"),
    ),
    "private": (
        _provider_pack("github", "github"),
        _provider_pack("mdn", "mdn"),
        _provider_pack("docker_hub", "docker hub"),
        _provider_pack("pypi", "pypi"),
        _provider_pack("wikipedia", "wikipedia"),
        _provider_pack("wikidata", "wikidata"),
        _provider_pack("hackernews", "hackernews"),
        _provider_pack("arxiv", "arxiv"),
        _provider_pack("crossref", "crossref"),
        _provider_pack("semantic_scholar", "semantic scholar"),
    ),
    "reference": (
        _provider_pack("wikipedia", "wikipedia"),
        _provider_pack("wikidata", "wikidata"),
    ),
    "community": (
        _provider_pack("hackernews", "hackernews"),
    ),
}


def _append_unique(values: list[str], value: object) -> None:
    text = _safe_log_value(value, limit=500).strip()
    if text and text not in values:
        values.append(text)


def _format_upstream_error(value: object) -> str:
    if isinstance(value, dict):
        engine = value.get("engine") or value.get("name") or value.get("engine_name")
        error = value.get("error") or value.get("exception") or value.get("message") or value.get("reason")
        if engine and error:
            return f"{engine}: {error}"
        if engine:
            return str(engine)
        if error:
            return str(error)
    if isinstance(value, (list, tuple)):
        parts = [str(part) for part in value if part not in (None, "")]
        return ": ".join(parts)
    return str(value)


def _normalize_upstream_diagnostics(data: dict) -> tuple[list[str], list[str]]:
    unresponsive_engines: list[str] = []
    upstream_errors: list[str] = []

    raw_unresponsive = data.get("unresponsive_engines") or []
    if not isinstance(raw_unresponsive, list):
        raw_unresponsive = [raw_unresponsive]

    for item in raw_unresponsive:
        if isinstance(item, dict):
            engine = item.get("engine") or item.get("name") or item.get("engine_name")
        elif isinstance(item, (list, tuple)) and item:
            engine = item[0]
        else:
            engine = item
        _append_unique(unresponsive_engines, engine)
        _append_unique(upstream_errors, _format_upstream_error(item))

    raw_errors = data.get("errors") or data.get("error") or []
    if isinstance(raw_errors, (str, dict)):
        raw_errors = [raw_errors]
    if isinstance(raw_errors, list):
        for item in raw_errors:
            _append_unique(upstream_errors, _format_upstream_error(item))

    return unresponsive_engines, upstream_errors


def _upstream_metadata(*responses: SearxngQueryResponse) -> dict:
    unresponsive_engines: list[str] = []
    upstream_errors: list[str] = []
    statuses = [response.upstream_status for response in responses]

    for response in responses:
        for engine in response.unresponsive_engines or []:
            _append_unique(unresponsive_engines, engine)
        for error in response.upstream_errors or []:
            _append_unique(upstream_errors, error)

    if statuses and all(status == "error" for status in statuses):
        upstream_status = "error"
    elif any(status in {"degraded", "error"} for status in statuses):
        upstream_status = "degraded"
    else:
        upstream_status = "ok"

    return {
        "upstream_status": upstream_status,
        "upstream_errors": upstream_errors,
        "unresponsive_engines": unresponsive_engines,
    }


def _upstream_error_response(exc: Exception) -> SearxngQueryResponse:
    return SearxngQueryResponse(
        results=[],
        upstream_status="error",
        upstream_errors=[f"SearXNG error: {_safe_log_value(exc)}"],
    )


def _record_searxng_attempt(name: str, upstream: SearxngQueryResponse) -> None:
    _record_provider_attempt(
        source="searxng",
        name=name,
        raw_results=len(upstream.results),
        upstream_status=upstream.upstream_status,
        response_time_ms=upstream.response_time_ms,
        upstream_errors=upstream.upstream_errors,
        unresponsive_engines=upstream.unresponsive_engines,
    )


def _record_searxng_error_attempt(name: str, exc: Exception, start: float) -> None:
    upstream = _upstream_error_response(exc)
    upstream.response_time_ms = round((time.time() - start) * 1000, 1)
    _record_searxng_attempt(name, upstream)


def _stats_key(source: str, name: str) -> str:
    return f"{source}:{name}"


def _format_ts(value: float | None) -> str | None:
    if value is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * percentile)))
    return round(ordered[index], 1)


def _record_provider_attempt(
    source: str,
    name: str,
    raw_results: int,
    upstream_status: str,
    response_time_ms: float,
    upstream_errors: list[str] | None = None,
    unresponsive_engines: list[str] | None = None,
) -> None:
    key = _stats_key(source, name)
    stats = _provider_attempt_stats.get(key)
    if stats is None:
        stats = ProviderAttemptStats(source=source, name=name)
        _provider_attempt_stats[key] = stats

    now = time.time()
    errors = upstream_errors or []
    unresponsive = unresponsive_engines or []

    stats.attempts += 1
    stats.total_raw_results += max(raw_results, 0)
    stats.last_status = upstream_status
    stats.last_attempt_at = now
    stats.latencies_ms.append(max(response_time_ms, 0.0))
    if len(stats.latencies_ms) > _PROVIDER_LATENCY_WINDOW:
        del stats.latencies_ms[: len(stats.latencies_ms) - _PROVIDER_LATENCY_WINDOW]

    if raw_results > 0 and upstream_status == "ok":
        stats.successes += 1
        stats.last_success_at = now
    if raw_results == 0:
        stats.empty += 1
    if upstream_status == "degraded":
        stats.degraded += 1
    if upstream_status == "error":
        stats.errors += 1
    if errors or unresponsive:
        stats.last_error = "; ".join([*errors, *[f"unresponsive: {engine}" for engine in unresponsive]])[:500]
    elif upstream_status == "ok":
        stats.last_error = None


def _provider_stats_row(stats: ProviderAttemptStats) -> dict:
    attempts = max(stats.attempts, 1)
    direct_engine_names = {
        item["name"]: item["engine_name"]
        for item in providers_catalog()
    }
    engine_name = direct_engine_names.get(stats.name, stats.name)
    avg_latency = round(sum(stats.latencies_ms) / len(stats.latencies_ms), 1) if stats.latencies_ms else 0.0
    success_rate = round(stats.successes / attempts, 3)
    empty_rate = round(stats.empty / attempts, 3)
    error_rate = round(stats.errors / attempts, 3)
    if stats.attempts == 0:
        health = "unknown"
    elif stats.last_status == "error" or error_rate >= 0.5:
        health = "error"
    elif stats.last_status == "degraded" or empty_rate >= 0.5:
        health = "degraded"
    elif success_rate >= 0.5:
        health = "healthy"
    else:
        health = "degraded"

    return {
        "source": stats.source,
        "name": stats.name,
        "engine_name": engine_name,
        "health": health,
        "attempts": stats.attempts,
        "successes": stats.successes,
        "degraded": stats.degraded,
        "errors": stats.errors,
        "empty": stats.empty,
        "success_rate": success_rate,
        "empty_rate": empty_rate,
        "error_rate": error_rate,
        "total_raw_results": stats.total_raw_results,
        "avg_raw_results": round(stats.total_raw_results / attempts, 2),
        "avg_latency_ms": avg_latency,
        "p95_latency_ms": _percentile(stats.latencies_ms, 0.95),
        "last_status": stats.last_status,
        "last_error": stats.last_error,
        "last_attempt_at": _format_ts(stats.last_attempt_at),
        "last_success_at": _format_ts(stats.last_success_at),
    }


def _provider_stats_snapshot() -> list[dict]:
    return [
        _provider_stats_row(stats)
        for _, stats in sorted(_provider_attempt_stats.items(), key=lambda item: item[0])
    ]


def _engine_key(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _disabled_engine_keys() -> set[str]:
    """Engine names disabled for AgentSearch in the admin panel."""
    try:
        return get_store().disabled_engine_keys()
    except Exception as exc:
        logger.warning("Could not read engine preferences: %s", exc)
        return set()


_search_providers_mod.browser_source_filter = (
    lambda source: _engine_key(str(source)) not in _disabled_engine_keys()
)


def _split_engine_list(value: str) -> list[str]:
    return [engine.strip() for engine in value.split(",") if engine.strip()]


def _searxng_object_list(resp, key: str) -> tuple[dict, list[dict]]:
    """Treat malformed upstream JSON as a gateway failure, not an API crash."""
    try:
        data = resp.json()
    except ValueError as exc:
        raise httpx.DecodingError("Invalid SearXNG JSON response") from exc
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise httpx.DecodingError(f"Invalid SearXNG {key} response")
    rows = data[key]
    if any(not isinstance(row, dict) for row in rows):
        raise httpx.DecodingError(f"Invalid SearXNG {key} entry")
    return data, rows


async def _enabled_engine_catalog() -> dict[str, EngineDescriptor]:
    """Return enabled engines keyed by normalized name and shortcut."""
    assert http_client is not None

    resp = await http_client.get(f"{SEARXNG_URL}/config", timeout=5.0)
    resp.raise_for_status()
    _, engines = _searxng_object_list(resp, "engines")

    catalog: dict[str, EngineDescriptor] = {}
    disabled = _disabled_engine_keys()
    for engine in engines:
        if not engine.get("enabled", False):
            continue
        if not isinstance(engine.get("categories", []), list):
            raise httpx.DecodingError("Invalid SearXNG engine categories")
        name = str(engine.get("name", "")).strip()
        if not name:
            continue
        if _engine_key(name) in disabled:
            continue
        descriptor = EngineDescriptor(
            name=name,
            shortcut=str(engine.get("shortcut", "")).strip(),
            categories=[str(category).lower() for category in engine.get("categories", [])],
        )
        catalog[_engine_key(name)] = descriptor
        if descriptor.shortcut:
            catalog[_engine_key(descriptor.shortcut)] = descriptor

    # AgentSearch-native optional engines (not part of the SearXNG catalog).
    for spec in CUSTOM_ENGINE_SPECS:
        name = str(spec["name"])
        if _engine_key(name) in disabled:
            continue
        descriptor = EngineDescriptor(
            name=name,
            shortcut=str(spec["shortcut"]),
            categories=[str(c).lower() for c in spec["categories"]],
        )
        catalog[_engine_key(descriptor.name)] = descriptor
        if descriptor.shortcut:
            catalog[_engine_key(descriptor.shortcut)] = descriptor

    return catalog


async def _resolve_engine_selection(
    engines: str | None, *, allow_partial: bool = False
) -> EngineSelection | None:
    """Validate explicit engine requests so SearXNG cannot fall back silently."""
    if not engines:
        return None

    requested = _split_engine_list(engines)
    if not requested:
        raise HTTPException(status_code=400, detail="No valid engine names provided")

    try:
        catalog = await _enabled_engine_catalog()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not validate engine list: {exc}") from exc

    invalid: list[str] = []
    selected: list[EngineDescriptor] = []
    seen: set[str] = set()
    for item in requested:
        descriptor = catalog.get(_engine_key(item))
        if descriptor is None:
            if allow_partial:
                continue
            invalid.append(item)
            continue
        if descriptor.name not in seen:
            selected.append(descriptor)
            seen.add(descriptor.name)

    if allow_partial and not selected:
        return None

    if invalid:
        preview = sorted({descriptor.name for descriptor in catalog.values()})[:25]
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Unknown or disabled search engine(s)",
                "invalid_engines": invalid,
                "hint": "Use /engines to inspect enabled engine names and shortcuts",
                "enabled_engine_examples": preview,
            },
        )

    return EngineSelection(
        value=",".join(descriptor.name for descriptor in selected),
        engines=selected,
    )


_EN_TECH_QUERY_RE = re.compile(
    r"\b(python|javascript|typescript|node\.?js|react|vue|angular|java|kotlin|swift|"
    r"golang|rust|c\+\+|c#|php|ruby|perl|sql|nosql|postgres(?:ql)?|mysql|sqlite|redis|"
    r"mongodb|bash|shell|zsh|linux|ubuntu|debian|docker|kubernetes|k8s|nginx|git|"
    r"github|gitlab|api|sdk|cli|json|yaml|xml|http|https|rest|graphql|websocket|"
    r"regex|asyncio|pytest|pip|npm|yarn|pnpm|cargo|maven|gradle|package|library|"
    r"framework|tutorial|install|installation|configure|configuration|debug|traceback|"
    r"exception|stack ?trace|compile|compiler|bug|error|function|class|module|async|"
    r"await|threading|multiprocessing|encoding|decode|encode)\b",
    re.I,
)
_EN_ACADEMIC_QUERY_RE = re.compile(
    r"\b(arxiv|preprint|paper|papers|journal|research|survey|study|dataset|benchmark|"
    r"citation|cite|doi|thesis|dissertation|literature review|meta-analysis|algorithm|"
    r"theorem|proof|experiment)\b",
    re.I,
)
# Vertical SearXNG engines appended to non-CJK default pools when query intent matches.
_EN_TECH_VERTICAL_ENGINES = ("stackoverflow",)
_EN_ACADEMIC_VERTICAL_ENGINES = ("arxiv",)


async def _default_search_engine_selection(
    query: str | None = None, *, domain: str | None = None
) -> EngineSelection | None:
    """Apply AgentSearch engine disables and query language to default search.

    When no overrides exist we keep the original behavior of letting SearXNG
    choose its default category engines. Once an engine is disabled, pass an
    explicit filtered list so disabled engines are not queried. For CJK queries,
    Baidu direct leads with Bing as fallback (Yandex and generic Sogou/Baidu
    native adapters produce poor/noisy Chinese results on direct connections).
    For non-CJK queries, enabled general engines (e.g. Bing + Naver) are used,
    and tech/academic queries get a matching vertical engine (Stack Overflow /
    arXiv) unless a domain filter is active.
    """
    if not _disabled_engine_keys():
        return None
    try:
        catalog = await _enabled_engine_catalog()
    except httpx.HTTPError:
        return None

    is_cjk = bool(query and re.search(r"[\u4e00-\u9fff]", query))
    # Engines excluded from *automatic* default pools (still enabled and usable via explicit engines=).
    # Default excludes yandex: direct-connection timeouts frequently degrade default pools without adding hits.
    exclude_auto = {
        part.strip().lower()
        for part in os.getenv("DEFAULT_POOL_EXCLUDE", "yandex").split(",")
        if part.strip()
    }
    unique: dict[str, EngineDescriptor] = {}
    for descriptor in catalog.values():
        if descriptor.name.lower() in exclude_auto:
            continue
        if descriptor.name in CUSTOM_ENGINE_NAMES and descriptor.name not in AUTO_POOL_CUSTOM_ENGINES:
            # Other custom engines (e.g. slow browser-based quark) stay explicit-only.
            continue
        unique[descriptor.name] = descriptor
    if not unique:
        raise HTTPException(status_code=503, detail="No search engines are enabled in AgentSearch")

    if is_cjk:
        selected = [
            unique[name]
            for name in ("baidu-direct", "shenma-direct", "toutiao-direct", "bing")
            if name in unique
        ]
        if not selected:
            selected = [
                d for d in unique.values()
                if d.name not in CUSTOM_ENGINE_NAMES and {"general", "web"}.intersection(d.categories)
            ] or list(unique.values())
    else:
        non_custom = {k: d for k, d in unique.items() if d.name not in CUSTOM_ENGINE_NAMES}
        pool = non_custom or unique
        preferred = [
            descriptor for descriptor in pool.values()
            if {"general", "web"}.intersection(descriptor.categories)
        ]
        selected = preferred or list(pool.values())
        if query and not domain:
            vertical_names: list[str] = []
            if _EN_TECH_QUERY_RE.search(query):
                vertical_names.extend(_EN_TECH_VERTICAL_ENGINES)
            if _EN_ACADEMIC_QUERY_RE.search(query):
                vertical_names.extend(_EN_ACADEMIC_VERTICAL_ENGINES)
            have = {descriptor.name for descriptor in selected}
            for name in vertical_names:
                descriptor = pool.get(name)
                if descriptor is not None and descriptor.name not in have:
                    selected.append(descriptor)
                    have.add(descriptor.name)

    return EngineSelection(
        value=",".join(descriptor.name for descriptor in selected),
        engines=selected,
    )


def _supports_site_search(selection: EngineSelection | None) -> bool:
    if selection is None:
        return True
    site_categories = {"general", "web"}
    return all(site_categories.intersection(engine.categories) for engine in selection.engines)


async def _query_searxng_remote(
    query: str,
    count: int = 10,
    engines: str | None = None,
    categories: str | None = None,
    timeout: float | None = None,
    *,
    language: str | None = None,
    time_range: str | None = None,
    page: int = 1,
) -> SearxngQueryResponse:
    """Query SearXNG and return raw results."""
    assert http_client is not None
    start = time.monotonic()
    params: dict = {"q": query, "format": "json", "pageno": max(1, int(page or 1))}
    if engines:
        params["engines"] = engines
    if categories:
        params["categories"] = categories
    if language and str(language).strip() and str(language).strip().lower() != "auto":
        params["language"] = str(language).strip()[:20]
    if time_range:
        params["time_range"] = str(time_range).strip().lower()
    request_kwargs = {"params": params}
    if timeout is not None:
        request_kwargs["timeout"] = timeout
    resp = await http_client.get(f"{SEARXNG_URL}/search", **request_kwargs)
    resp.raise_for_status()
    data, results = _searxng_object_list(resp, "results")
    for result in results:
        if any(key in result and not isinstance(result[key], str)
               for key in ("url", "title", "content", "snippet")):
            raise httpx.DecodingError("Invalid SearXNG result text field")
    unresponsive_engines, upstream_errors = _normalize_upstream_diagnostics(data)
    upstream_status = "degraded" if unresponsive_engines or upstream_errors else "ok"
    return SearxngQueryResponse(
        results=results[:count * 3],
        upstream_status=upstream_status,
        upstream_errors=upstream_errors,
        unresponsive_engines=unresponsive_engines,
        response_time_ms=round((time.monotonic() - start) * 1000, 1),
    )


_CUSTOM_ENGINE_BY_KEY = {_engine_key(spec["name"]): str(spec["name"]) for spec in CUSTOM_ENGINE_SPECS}


def _split_custom_engine_param(engines: str | None) -> tuple[list[str], list[str]]:
    if not engines:
        return [], []
    custom: list[str] = []
    remaining: list[str] = []
    for raw in _split_engine_list(engines):
        canonical = _CUSTOM_ENGINE_BY_KEY.get(_engine_key(raw))
        if canonical:
            if canonical not in custom:
                custom.append(canonical)
        else:
            remaining.append(raw)
    return custom, remaining


def _time_range_extra(time_range: str | None, language: str | None, page: int) -> dict[str, Any]:
    # Only pass non-default kwargs so older wrappers/mocks with fixed signatures stay compatible.
    extra: dict[str, Any] = {}
    if language and str(language).strip():
        extra["language"] = str(language).strip()[:20]
    if time_range:
        extra["time_range"] = str(time_range).strip().lower()
    if page and int(page) != 1:
        extra["page"] = int(page)
    return extra


def _unwrap_query_param(value: Any) -> Any:
    """Unwrap FastAPI Query defaults when route functions are called directly in Python."""
    return value.default if value.__class__.__name__ == "Query" and hasattr(value, "default") else value


def _with_time_range_engine(engines_value: str, time_range: str | None, allow_augment: bool = True) -> str:
    """Ensure a time_range-capable engine is present on automatic pools.

    SearXNG skips any engine with time_range_support=False (notably Bing web) when
    time_range is passed, which otherwise yields 0 results from the SearXNG leg.
    Only augment automatic pools (allow_augment=True); explicit engines= are respected as-is.
    """
    if not time_range or not allow_augment:
        return engines_value
    parts = [x.strip() for x in (engines_value or "").split(",") if x.strip()]
    lower = {x.lower() for x in parts}
    if "yandex" not in lower and "yandex" not in _disabled_engine_keys():
        parts.append("yandex")
    return ",".join(parts)


def _validate_time_range_param(value: str | None) -> str | None:
    value = _unwrap_query_param(value)
    if value is None or not str(value).strip():
        return None
    normalized = str(value).strip().lower()
    if normalized not in {"day", "week", "month", "year"}:
        raise HTTPException(status_code=400, detail="Invalid time_range (use day, week, month, or year)")
    return normalized


async def _query_searxng(
    query: str,
    count: int = 10,
    engines: str | None = None,
    categories: str | None = None,
    timeout: float | None = None,
    *,
    language: str | None = None,
    time_range: str | None = None,
    page: int = 1,
) -> SearxngQueryResponse:
    """Route a query to SearXNG and/or selected AgentSearch-native custom engines."""
    extra = _time_range_extra(time_range, language, page)
    if not engines and categories is None:
        # Ensure secondary endpoints (deep_search, policy_search, etc.) also
        # respect AgentSearch engine disables rather than hitting all native
        # SearXNG default-category engines.
        default_selection = await _default_search_engine_selection(query=query)
        if default_selection is not None:
            engines = default_selection.value
    custom_names, remaining = _split_custom_engine_param(engines)
    if not custom_names:
        return await _query_searxng_remote(
            query, count=count, engines=engines, categories=categories, timeout=timeout, **extra
        )

    async def _custom_part(name: str) -> SearxngQueryResponse:
        try:
            timeout_s = float(os.getenv("CUSTOM_ENGINE_QUERY_TIMEOUT", "18"))
        except (TypeError, ValueError):
            timeout_s = 18.0
        timeout_s = min(max(timeout_s, 3.0), 60.0)
        try:
            custom_extra = {"page": int(page)} if page and int(page) != 1 else {}
            outcome = await asyncio.wait_for(
                query_custom_engine(name, query, count * 2, **custom_extra),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            return SearxngQueryResponse(
                results=[],
                upstream_status="error",
                upstream_errors=[f"{name}: timed out after {timeout_s:.0f}s"],
                unresponsive_engines=[name],
            )
        if outcome.error:
            reason = outcome.error if outcome.error.startswith(name) else f"{name}: {outcome.error}"
            return SearxngQueryResponse(
                results=[],
                upstream_status="error",
                upstream_errors=[reason],
                unresponsive_engines=[name],
            )
        return SearxngQueryResponse(results=outcome.results, upstream_status="ok")

    coroutines = []
    include_searxng = bool(remaining) or not engines
    if include_searxng:
        async def _safe_searxng() -> SearxngQueryResponse:
            try:
                return await _query_searxng_remote(
                    query,
                    count=count,
                    engines=(",".join(remaining) if remaining else None),
                    categories=categories,
                    timeout=timeout,
                    **extra,
                )
            except httpx.HTTPError as exc:
                return SearxngQueryResponse(
                    results=[],
                    upstream_status="error",
                    upstream_errors=[f"SearXNG error: {_safe_log_value(exc)}"],
                    unresponsive_engines=[],
                )
        coroutines.append(_safe_searxng())

    for name in custom_names:
        coroutines.append(_custom_part(name))

    parts: list[SearxngQueryResponse] = list(await asyncio.gather(*coroutines))
    merged_results: list[dict] = []
    for part in parts:
        merged_results.extend(part.results)
    meta = _upstream_metadata(*parts)
    return SearxngQueryResponse(
        results=merged_results[:count * (3 + 2 * len(custom_names))],
        upstream_status=meta["upstream_status"],
        upstream_errors=meta["upstream_errors"],
        unresponsive_engines=meta["unresponsive_engines"],
        response_time_ms=round(sum(p.response_time_ms for p in parts), 1),
    )


def _normalize_domain_filter(value: str) -> str:
    """Return a hostname from a domain filter value."""
    raw = value.strip().lower().strip(".")
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else f"//{raw}")
    host = (parsed.hostname or raw).lower().strip(".")
    return host


def _result_hostname(url: str) -> str:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower().strip(".")


def _hostname_matches(hostname: str, domain: str) -> bool:
    if not hostname or not domain:
        return False
    return hostname == domain or hostname.endswith(f".{domain}")


def _domain_scoped_query(query: str, domain: str) -> str:
    site_clause = f"site:{domain}"
    if re.search(rf"(?i)(^|\s){re.escape(site_clause)}(\s|$)", query):
        return query
    return f"{site_clause} {query}"


def _normalize_search_mode(mode: str) -> str:
    normalized = mode.strip().lower()
    if normalized not in SEARCH_STRATEGY_MODES:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Unknown search strategy mode",
                "mode": mode,
                "available_modes": sorted(SEARCH_STRATEGY_MODES),
            },
        )
    return normalized


def _filter_search_results(
    results: list[SearchResult],
    domain: str | None = None,
    exclude_domains: str | None = None,
) -> list[SearchResult]:
    if domain:
        include_domain = _normalize_domain_filter(domain)
        results = [r for r in results if _hostname_matches(_result_hostname(r.url), include_domain)]
    if exclude_domains:
        excluded = [_normalize_domain_filter(d) for d in exclude_domains.split(",")]
        excluded = [d for d in excluded if d]
        results = [
            r for r in results
            if not any(_hostname_matches(_result_hostname(r.url), d) for d in excluded)
        ]
    return results


def _result_key(result: SearchResult) -> str:
    return result.url.rstrip("/")


def _renumber_results(results: list[SearchResult]) -> None:
    for index, result in enumerate(results, start=1):
        result.position = index


def _ensure_strategy_coverage(
    ranked_results: list[SearchResult],
    coverage_groups: list[list[SearchResult]],
    count: int,
) -> list[SearchResult]:
    selected = list(ranked_results[:count])
    if count <= 1 or not selected:
        return selected

    selected_keys = {_result_key(result) for result in selected}
    replace_at = len(selected) - 1

    for group in coverage_groups:
        if any(_result_key(result) in selected_keys for result in group):
            continue

        candidate = next((result for result in group if _result_key(result) not in selected_keys), None)
        if candidate is None:
            continue

        candidate_key = _result_key(candidate)
        if len(selected) < count:
            selected.append(candidate)
            selected_keys.add(candidate_key)
            continue

        if replace_at <= 0:
            break

        removed = selected[replace_at]
        selected[replace_at] = candidate
        selected_keys.discard(_result_key(removed))
        selected_keys.add(candidate_key)
        replace_at -= 1

    _renumber_results(selected)
    return selected


async def _attach_content(results: list[SearchResult]) -> None:
    if not results:
        return
    assert http_client is not None
    try:
        attach_timeout = float(os.getenv("FETCH_ATTACH_TIMEOUT", "20"))
    except (TypeError, ValueError):
        attach_timeout = 20.0
    attach_timeout = min(max(attach_timeout, 2.0), 120.0)

    async def _fetch_one(index: int, target_url: str):
        kc = await kill_chain(
            http_client,
            target_url,
            searxng_url=SEARXNG_URL,
            content_cache=content_cache,
            max_chars=None,
            skip_cache=False,
        )
        return index, kc

    tasks = [asyncio.create_task(_fetch_one(i, r.url)) for i, r in enumerate(results)]
    done, pending = await asyncio.wait(tasks, timeout=attach_timeout)
    for task in done:
        if task.cancelled():
            continue
        try:
            idx, kc = task.result()
        except Exception:
            continue
        results[idx].content = kc.content
        if content_cache and kc.content:
            try:
                await content_cache.log_fetch(
                    kc.url, kc.strategy, True, kc.chars,
                    kc.strategies_tried, kc.error,
                )
            except Exception:
                pass
    # Cancel slow stragglers instead of failing the whole search.
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _search_strategy_impl(
    q: str,
    count: int,
    mode: str,
    domain: str | None = None,
    exclude_domains: str | None = None,
    fetch: bool = False,
    rerank: bool | None = None,
    time_range: str | None = None,
    page: int = 1,
    language: str | None = None,
) -> SearchResponse:
    """Run a named strategy without silently falling through to default engines."""
    start = time.time()

    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' cannot be empty")
    if len(q) > 500:
        raise HTTPException(status_code=400, detail="Query too long (max 500 chars)")

    time_range = _validate_time_range_param(time_range)
    page = _unwrap_query_param(page)
    language = _unwrap_query_param(language)
    page = max(1, min(int(page or 1), 50))
    normalized_mode = _normalize_search_mode(mode)
    cache_domain = domain or ""
    cache_exclude_domains = exclude_domains or ""
    cache_engines = (
        f"mode:{normalized_mode}"
        + ("|rr=1" if is_rerank_available(rerank) else "")
        + f"|p={page}|tr={time_range or ''}|lang={language or ''}"
    )
    cached_resp = cache.get(q, cache_engines, count, cache_domain, cache_exclude_domains, fetch)
    if cached_resp is not None:
        cached_resp.meta.cached = True
        cached_resp.meta.response_time_ms = round((time.time() - start) * 1000, 1)
        return cached_resp

    combined_raw: list[dict] = []
    coverage_groups: list[list[SearchResult]] = []
    upstream_responses: list[SearxngQueryResponse] = []
    engine_attempts: list[dict] = []
    queries_used: list[str] = []
    fallback_reason: str | None = None

    for index, pack in enumerate(SEARCH_STRATEGY_MODES[normalized_mode]):
        if normalized_mode == "general" and pack.provider == "browser" and not browser_discovery_available():
            continue
        engine_selection = None
        catalog_error = None
        if pack.source == "searxng":
            try:
                engine_selection = await _resolve_engine_selection(
                    ",".join(pack.engines), allow_partial=True
                )
            except HTTPException as exc:
                if normalized_mode != "general" or exc.status_code != 502 or not browser_discovery_available():
                    raise
                catalog_error = exc
        if pack.source == "searxng" and engine_selection is None and catalog_error is None:
            continue
        if normalized_mode == "general" and engine_selection is not None:
            # Merge remaining enabled general engines (e.g. yandex) into the first
            # pack so disabled duckduckgo/brave do not force a narrow fallback chain.
            default_general = await _default_search_engine_selection(query=q, domain=domain)
            if default_general is not None:
                merged_names = list(dict.fromkeys(
                    engine_selection.value.split(",") + [d.name for d in default_general.engines]
                ))
                merged_desc = list(engine_selection.engines)
                have_names = {d.name for d in merged_desc}
                for d in default_general.engines:
                    if d.name not in have_names:
                        merged_desc.append(d)
                        have_names.add(d.name)
                engine_selection = EngineSelection(value=",".join(merged_names), engines=merged_desc)
        if pack.source == "provider" and pack.provider in _PROVIDER_PREF_KEYS:
            if not (_PROVIDER_PREF_KEYS[pack.provider] - _disabled_engine_keys()):
                # Respect engine disables for direct provider adapters too.
                continue
        query_text = q
        if domain and (pack.source == "searxng" or pack.provider == "browser"):
            include_domain = _normalize_domain_filter(domain)
            if include_domain and _supports_site_search(engine_selection):
                query_text = _domain_scoped_query(q, include_domain)
        if query_text != q:
            _append_unique(queries_used, query_text)

        provider_name: str | None = None
        if pack.source == "provider":
            if not pack.provider:
                raise HTTPException(status_code=500, detail=f"Strategy pack '{pack.label or pack.source}' has no provider")
            assert http_client is not None
            provider = provider_by_name(pack.provider)
            if pack.provider == "browser":
                upstream = await provider.search(http_client, query_text, count, domain=domain, exclude_domains=exclude_domains)
            else:
                upstream = await provider.search(http_client, query_text, count * 2)
            provider_name = upstream.provider
        elif pack.source == "searxng":
            if engine_selection is None and catalog_error is None:
                raise HTTPException(status_code=500, detail=f"Strategy pack '{pack.label or pack.source}' has no engines")
            try:
                if catalog_error:
                    raise httpx.ConnectError(str(catalog_error.detail))
                qs_engines = _with_time_range_engine(engine_selection.value, time_range, allow_augment=True)
                upstream = await _query_searxng(
                    query_text,
                    count * 2,
                    qs_engines,
                    categories=pack.categories,
                    **_time_range_extra(time_range, language, page),
                )
            except httpx.HTTPError as exc:
                upstream = _upstream_error_response(exc)
            provider_name = "searxng"
        else:
            raise HTTPException(status_code=500, detail=f"Unknown strategy source: {pack.source}")

        upstream_responses.append(upstream)
        ranking_raw = upstream.results
        if normalized_mode == "academic":
            # Apply restrictions before identifier merging chooses one URL.
            # Otherwise a DOI alias can hide an eligible arXiv/publisher URL.
            include = _normalize_domain_filter(domain) if domain else ""
            excluded = [_normalize_domain_filter(d) for d in (exclude_domains or "").split(",")]
            ranking_raw = [r for r in ranking_raw
                           if (not domain or _hostname_matches(_result_hostname(r["url"]), include))
                           and not any(_hostname_matches(_result_hostname(r["url"]), d) for d in excluded)]
        combined_raw.extend(ranking_raw)
        pack_results = _filter_search_results(
            (rank_academic(ranking_raw, query=q) if normalized_mode == "academic" else
             deduplicate_with_scoring(upstream.results, query=q if normalized_mode in {"general", "browser"} else None)),
            domain=domain,
            exclude_domains=exclude_domains,
        )
        if pack_results:
            coverage_groups.append(pack_results)
        current_results = _filter_search_results(
            (rank_academic(combined_raw, query=q) if normalized_mode == "academic" else
             deduplicate_with_scoring(combined_raw, query=q if normalized_mode in {"general", "browser"} else None)),
            domain=domain,
            exclude_domains=exclude_domains,
        )
        engine_names = (
            [engine.name for engine in engine_selection.engines]
            if engine_selection
            else [pack.label or pack.source]
        )
        stats_name = engine_selection.value if engine_selection else (pack.provider or pack.label or pack.source)
        _record_provider_attempt(
            source=pack.source,
            name=stats_name,
            raw_results=len(upstream.results),
            upstream_status=upstream.upstream_status,
            response_time_ms=getattr(upstream, "response_time_ms", 0.0),
            upstream_errors=upstream.upstream_errors,
            unresponsive_engines=upstream.unresponsive_engines,
        )
        engine_attempts.append({
            "mode": normalized_mode,
            "source": pack.source,
            "provider": provider_name,
            "engines": engine_names,
            "engine_query": engine_selection.value if engine_selection else None,
            "categories": pack.categories,
            "query": query_text,
            "raw_results": len(upstream.results),
            "combined_total": len(current_results),
            "response_time_ms": getattr(upstream, "response_time_ms", 0.0),
            "upstream_status": upstream.upstream_status,
            "upstream_errors": upstream.upstream_errors or [],
            "unresponsive_engines": upstream.unresponsive_engines or [],
            **({"browser_attempts": upstream.attempts} if pack.provider == "browser" else {}),
        })

        if normalized_mode == "general" and len(current_results) >= count:
            break
        if normalized_mode == "general" and index < len(SEARCH_STRATEGY_MODES[normalized_mode]) - 1:
            fallback_reason = "no_results" if not upstream.results else "insufficient_results"

    ranked_results = _filter_search_results(
        (rank_academic(combined_raw, query=q) if normalized_mode == "academic" else
         deduplicate_with_scoring(combined_raw, query=q if normalized_mode in {"general", "browser"} else None)),
        domain=domain,
        exclude_domains=exclude_domains,
    )
    # An explicit Python package lookup should not lose its exact registry
    # result just to make room for a less relevant provider's first hit.
    package_tokens = set(re.findall(r"[a-z0-9][a-z0-9_.-]*", q.casefold()))
    package_lookup = normalized_mode == "code" and (
        "pypi" in package_tokens or ("python" in package_tokens and "package" in package_tokens)
    )
    preferred = [r for r in ranked_results if package_lookup and "pypi" in r.engines
                 and r.title.casefold() in package_tokens
                 and _result_hostname(r.url) == "pypi.org"][:count]
    preferred_keys = {_result_key(r) for r in preferred}
    remaining = [r for r in ranked_results if _result_key(r) not in preferred_keys]
    groups = [[r for r in group if _result_key(r) not in preferred_keys] for group in coverage_groups]
    did_rerank, rerank_ms = False, 0.0
    if is_rerank_available(rerank):
        results, did_rerank, rerank_ms = await apply_rerank(q, ranked_results, count, rerank)
    else:
        results = (ranked_results[:count] if normalized_mode == "academic" else
                   preferred + _ensure_strategy_coverage(remaining, groups, count - len(preferred)))
    _renumber_results(results)

    if fetch:
        await _attach_content(results)

    engines_used = list({e for r in results for e in r.engines})
    elapsed = round((time.time() - start) * 1000, 1)

    await query_db.log_query(f"{q} mode:{normalized_mode}", engines_used, len(results), elapsed)

    response = SearchResponse(
        results=results,
        meta=SearchMeta(
            query=q,
            total=len(results),
            engines_used=engines_used,
            cached=False,
            response_time_ms=elapsed,
            queries_used=queries_used or None,
            mode=normalized_mode,
            engine_attempts=engine_attempts,
            fallback_reason=fallback_reason,
            reranked=did_rerank,
            rerank_time_ms=rerank_ms,
            page=page,
            time_range=time_range,
            **_upstream_metadata(*upstream_responses),
        ),
    )

    # An outage must not hide recovery for the normal one-hour result TTL.
    if response.results or response.meta.upstream_status == "ok":
        cache.set(q, cache_engines, count, response, cache_domain, cache_exclude_domains, fetch)
    return response


# =========================================================================
# SEARCH ENDPOINTS
# =========================================================================

@app.get("/search", response_model=SearchResponse)
async def search(
    q: str = Query(..., description="Search query"),
    count: int = Query(10, ge=1, le=50, description="Number of results"),
    engines: str | None = Query(None, description="Comma-separated engine names"),
    mode: str | None = Query(None, description="Named strategy: general, browser, code, academic, news, private, reference, or community"),
    domain: str | None = Query(None, description="Filter results to this domain"),
    exclude_domains: str | None = Query(None, description="Comma-separated domains to exclude"),
    fetch: bool = Query(False, description="Fetch page content via kill chain"),
    rerank: bool | None = Query(None, description="Use local reranker on an expanded candidate pool (default: server RERANK_DEFAULT)"),
    time_range: str | None = Query(None, description="Time filter day/week/month/year for time-capable engines (bing web lacks support and is skipped by SearXNG; auto pools also include yandex for time_range)"),
    page: int = Query(1, ge=1, le=50, description="1-based result page (mapped to SearXNG pageno)"),
    language: str | None = Query(None, max_length=20, description="Optional SearXNG language hint (e.g. zh-CN, en-US); omit for auto/mixed-language"),
) -> SearchResponse:
    """Search the web and return deduplicated, scored results."""
    start = time.time()

    if mode:
        if engines:
            raise HTTPException(status_code=400, detail="Use either 'mode' or 'engines', not both")
        return await _search_strategy_impl(
            q=q,
            count=count,
            mode=mode,
            domain=domain,
            exclude_domains=exclude_domains,
            fetch=fetch,
            rerank=rerank,
            time_range=time_range,
            page=page,
            language=language,
        )

    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' cannot be empty")
    if len(q) > 500:
        raise HTTPException(status_code=400, detail="Query too long (max 500 chars)")

    engine_selection = await _resolve_engine_selection(engines)
    if not engines and engine_selection is None:
        engine_selection = await _default_search_engine_selection(query=q, domain=domain)
    resolved_engines = engine_selection.value if engine_selection else ""
    cache_domain = domain or ""
    cache_exclude_domains = exclude_domains or ""
    want_rerank = is_rerank_available(rerank)
    time_range = _validate_time_range_param(time_range)
    page = _unwrap_query_param(page)
    language = _unwrap_query_param(language)
    page = max(1, min(int(page or 1), 50))
    lang_norm = (language or "").strip()[:20] or None
    cache_key_engines = (f"{resolved_engines}|rr=1" if want_rerank else resolved_engines) + f"|p={page}|tr={time_range or ''}|lang={lang_norm or ''}"
    target_count = recall_size_for(count, rerank)
    cached_resp = cache.get(q, cache_key_engines, count, cache_domain, cache_exclude_domains, fetch)
    if cached_resp is not None:
        cached_resp.meta.cached = True
        cached_resp.meta.response_time_ms = round((time.time() - start) * 1000, 1)
        return cached_resp

    query_text = q
    if domain:
        include_domain = _normalize_domain_filter(domain)
        if include_domain and _supports_site_search(engine_selection):
            query_text = _domain_scoped_query(q, include_domain)

    searx_error = None
    try:
        query_engines = _with_time_range_engine(resolved_engines, time_range, allow_augment=not engines)
        upstream = await _query_searxng(query_text, count * 2, query_engines or None, **_time_range_extra(time_range, lang_norm, page))
    except httpx.HTTPError as e:
        if engines or not browser_discovery_available():
            _record_searxng_error_attempt(resolved_engines or "default", e, start)
            raise HTTPException(status_code=502, detail=f"SearXNG error: {e}")
        searx_error = e
        upstream = _upstream_error_response(e)

    _record_searxng_attempt(resolved_engines or "default", upstream)

    results = deduplicate_with_scoring(upstream.results, query=q)
    results = _filter_search_results(results, domain=domain, exclude_domains=exclude_domains)[:target_count]
    upstream_responses = [upstream]
    browser_attempts = []
    fallback_reason = None
    if not engines and len(results) < count and browser_discovery_available():
        fallback_reason = "no_results" if not results else "insufficient_results"
        browser = await provider_by_name("browser").search(http_client, query_text, count,
                                                            domain=domain, exclude_domains=exclude_domains)
        upstream_responses.append(browser)
        _record_provider_attempt(source="provider", name="browser", raw_results=len(browser.results),
                                 upstream_status=browser.upstream_status, response_time_ms=browser.response_time_ms,
                                 upstream_errors=browser.upstream_errors)
        browser_attempts = [{"source": "provider", "provider": "browser", "query": query_text,
                             "raw_results": len(browser.results), "upstream_status": browser.upstream_status,
                             "upstream_errors": browser.upstream_errors, "browser_attempts": browser.attempts}]
        results = _filter_search_results(deduplicate_with_scoring(upstream.results + browser.results, query=q),
                                         domain=domain, exclude_domains=exclude_domains)[:target_count]
    if searx_error and not results:
        raise HTTPException(status_code=502, detail={"message": "Search and browser discovery failed",
                                                     "upstream_errors": _upstream_metadata(*upstream_responses)["upstream_errors"],
                                                     "engine_attempts": browser_attempts})

    did_rerank, rerank_ms = False, 0.0
    if want_rerank:
        results, did_rerank, rerank_ms = await apply_rerank(q, results, count, rerank)
        _renumber_results(results)

    # Fetch content via kill chain if requested
    if fetch and results:
        await _attach_content(results)

    engines_used = list({e for r in results for e in r.engines})
    elapsed = round((time.time() - start) * 1000, 1)

    await query_db.log_query(q, engines_used, len(results), elapsed)

    response = SearchResponse(
        results=results,
        meta=SearchMeta(
            query=q,
            total=len(results),
            engines_used=engines_used,
            cached=False,
            response_time_ms=elapsed,
            queries_used=[query_text] if query_text != q else None,
            engine_attempts=browser_attempts,
            fallback_reason=fallback_reason,
            reranked=did_rerank,
            rerank_time_ms=rerank_ms,
            page=page,
            time_range=time_range,
            **_upstream_metadata(*upstream_responses),
        ),
    )

    if response.results or response.meta.upstream_status == "ok":
        cache.set(q, cache_key_engines, count, response, cache_domain, cache_exclude_domains, fetch)
    return response


@app.get("/search/strategy", response_model=SearchResponse)
async def search_strategy(
    q: str = Query(..., description="Search query"),
    mode: str = Query("general", description="Named strategy: general, browser, code, academic, news, private, reference, or community"),
    count: int = Query(10, ge=1, le=50, description="Number of results"),
    domain: str | None = Query(None, description="Filter results to this domain"),
    exclude_domains: str | None = Query(None, description="Comma-separated domains to exclude"),
    fetch: bool = Query(False, description="Fetch page content via kill chain"),
    rerank: bool | None = Query(None, description="Use local reranker on an expanded candidate pool"),
    time_range: str | None = Query(None, description="Time filter: day, week, month, or year"),
    page: int = Query(1, ge=1, le=50, description="1-based result page"),
    language: str | None = Query(None, max_length=20, description="Optional SearXNG language hint"),
) -> SearchResponse:
    """Search using a named strategy with visible engine-pack attempts."""
    return await _search_strategy_impl(
        q=q,
        count=count,
        mode=mode,
        domain=domain,
        exclude_domains=exclude_domains,
        fetch=fetch,
        rerank=rerank,
        time_range=time_range,
        page=page,
        language=language,
    )


@app.get("/search/extract", response_model=SearchResponse)
async def search_extract(
    q: str = Query(..., description="Search query"),
    count: int = Query(5, ge=1, le=20, description="Number of results"),
    engines: str | None = Query(None, description="Comma-separated engine names"),
    mode: str | None = Query(None, description="Named strategy: general, browser, code, academic, news, private, reference, or community"),
    rerank: bool | None = Query(None, description="Use local reranker on an expanded candidate pool"),
    time_range: str | None = Query(None, description="Time filter: day, week, month, or year"),
    page: int = Query(1, ge=1, le=50, description="1-based result page"),
    language: str | None = Query(None, max_length=20, description="Optional SearXNG language hint"),
) -> SearchResponse:
    """Search and extract content from top results via kill chain."""
    return await search(q=q, count=count, engines=engines, mode=mode, domain=None, exclude_domains=None, fetch=True, rerank=rerank, time_range=time_range, page=page, language=language)


@app.get("/search/deep", response_model=SearchResponse)
async def search_deep(
    q: str = Query(..., description="Search query"),
    count: int = Query(10, ge=1, le=50, description="Number of results"),
) -> SearchResponse:
    """Multi-query fusion search with intelligent query variations."""
    start = time.time()

    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' cannot be empty")

    query_variations = generate_query_variations(q)

    async def _search_one(query: str) -> SearxngQueryResponse:
        try:
            return await _query_searxng(query, count)
        except httpx.HTTPError as exc:
            return _upstream_error_response(exc)

    all_raw = await asyncio.gather(*[_search_one(v) for v in query_variations])

    combined = []
    for upstream in all_raw:
        combined.extend(upstream.results)

    results = deduplicate_with_scoring(combined)[:count]

    engines_used = list({e for r in results for e in r.engines})
    elapsed = round((time.time() - start) * 1000, 1)

    await query_db.log_query(q, engines_used, len(results), elapsed)

    return SearchResponse(
        results=results,
        meta=SearchMeta(
            query=q,
            total=len(results),
            engines_used=engines_used,
            cached=False,
            response_time_ms=elapsed,
            queries_used=query_variations,
            **_upstream_metadata(*all_raw),
        ),
    )


@app.get("/search/policy", response_model=SearchResponse)
async def search_policy(
    q: str = Query(..., description="Policy/geopolitical search query"),
    count: int = Query(10, ge=1, le=50, description="Number of results"),
    fetch: bool = Query(False, description="Fetch page content via kill chain"),
) -> SearchResponse:
    """Policy-optimized search: domain quality ranking, junk filtering, source library.

    Enhances standard search with:
    1. Source library lookup — returns curated URLs for known topics
    2. Query enhancement — appends analytical terms to avoid homepages
    3. Domain quality re-ranking — boosts think tanks, penalizes junk
    4. Junk filtering — removes dictionaries, tourism, gaming results
    """
    from app.source_library import get_sources, rank_results, filter_junk

    start = time.time()

    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' cannot be empty")

    # Step 1: Check source library for curated URLs
    library_sources = get_sources(q)
    library_results = []
    if library_sources:
        for src in library_sources[:5]:  # Top 5 curated sources
            library_results.append(SearchResult(
                title=f"[Library] {src.get('institution', '')}: {src.get('title', '')}",
                url=src["url"],
                snippet=f"Curated source from {src.get('institution', '')}. {src.get('date', '')}",
                engines=["source_library"],
                score=1.0,
                position=0,
                content=None,
            ))

    # Step 2: Enhanced search queries
    enhanced_queries = [q]
    q_lower = q.lower()
    # Add analytical terms if not already present
    if not any(term in q_lower for term in ["analysis", "assessment", "report", "implications", "strategy"]):
        enhanced_queries.append(f"{q} analysis assessment")
    # Add think tank search
    enhanced_queries.append(f"{q} CSIS RAND Brookings CFR")

    # Step 3: Run searches
    async def _search_one(query: str) -> SearxngQueryResponse:
        try:
            return await _query_searxng(query, count * 2)
        except httpx.HTTPError as exc:
            return _upstream_error_response(exc)

    all_raw = await asyncio.gather(*[_search_one(v) for v in enhanced_queries])

    combined = []
    for upstream in all_raw:
        combined.extend(upstream.results)

    results = deduplicate_with_scoring(combined)

    # Step 4: Filter junk results
    results_dicts = [{"url": r.url, "title": r.title, "score": r.score, "snippet": r.snippet, "engines": r.engines} for r in results]
    results_dicts = filter_junk(results_dicts)

    # Step 5: Re-rank by domain quality
    results_dicts = rank_results(results_dicts)

    # Convert back to SearchResult objects
    search_results = []
    for rd in results_dicts[:count]:
        search_results.append(SearchResult(
            title=rd.get("title", ""),
            url=rd.get("url", ""),
            snippet=rd.get("snippet", ""),
            engines=rd.get("engines", []),
            score=rd.get("policy_score", rd.get("score", 0.5)),
            position=0,
            content=None,
        ))

    # Prepend library results (they always come first)
    all_results = library_results + search_results
    all_results = all_results[:count]

    # Fetch content if requested
    if fetch and all_results:
        assert http_client is not None
        kc_results = await kill_chain_batch(
            http_client,
            [r.url for r in all_results],
            searxng_url=SEARXNG_URL,
            content_cache=content_cache,
            max_concurrent=5,
        )
        for result, kc in zip(all_results, kc_results):
            result.content = kc.content
            if content_cache:
                await content_cache.log_fetch(
                    kc.url, kc.strategy, kc.success, kc.chars,
                    kc.strategies_tried, kc.error,
                )

    engines_used = list({e for r in all_results for e in r.engines})
    elapsed = round((time.time() - start) * 1000, 1)

    await query_db.log_query(q, engines_used, len(all_results), elapsed)

    return SearchResponse(
        results=all_results,
        meta=SearchMeta(
            query=q,
            total=len(all_results),
            engines_used=engines_used,
            cached=False,
            response_time_ms=elapsed,
            queries_used=enhanced_queries,
            **_upstream_metadata(*all_raw),
        ),
    )


# =========================================================================
# SOURCE TRACER ENDPOINTS
# =========================================================================

@app.get("/search/sources")
async def search_sources(
    q: str = Query(..., description="Topic to trace primary sources for"),
    count: int = Query(15, ge=1, le=30, description="Max results"),
    fetch: bool = Query(False, description="Also extract content via kill chain"),
) -> dict:
    """Trace primary sources for a topic.

    Instead of fighting paywalls, go upstream. Find the think tanks,
    government agencies, and research institutions that produce the
    data that journalists wrap narratives around.

    Returns ranked sources from ~50 curated institutions.
    """
    start = time.time()

    result = await trace_sources(
        query=q,
        searxng_url=SEARXNG_URL,
        max_results=count,
    )

    # Optionally fetch content from sources
    if fetch and result["sources"]:
        assert http_client is not None
        kc_results = await kill_chain_batch(
            http_client,
            [s["url"] for s in result["sources"]],
            searxng_url=SEARXNG_URL,
            content_cache=content_cache,
            max_concurrent=5,
        )
        for source, kc in zip(result["sources"], kc_results):
            source["content"] = kc.content
            source["content_chars"] = kc.chars
            source["content_strategy"] = kc.strategy
            if content_cache:
                await content_cache.log_fetch(
                    kc.url, kc.strategy, kc.success, kc.chars,
                    kc.strategies_tried, kc.error,
                )

    result["response_time_ms"] = round((time.time() - start) * 1000, 1)
    return result


@app.get("/search/sources/institutions")
async def list_institutions(
    topic: str | None = Query(None, description="Filter by topic tag"),
) -> dict:
    """List all institutions in the source registry."""
    registry = get_institution_registry()
    if topic:
        registry = [i for i in registry if topic.lower() in i["topics"]]
    return {
        "total": len(registry),
        "institutions": registry,
    }


@app.get("/search/stats", response_model=SearchStats)
async def search_stats() -> SearchStats:
    """Get search query statistics and engine performance."""
    stats = await query_db.get_stats()
    return SearchStats(
        total_queries=stats["total_queries"],
        queries_per_engine=stats["queries_per_engine"],
        avg_results_per_engine=stats["avg_results_per_engine"],
    )


def _trust_info(trust) -> TrustInfo | None:
    if not trust:
        return None
    return TrustInfo(
        domain=trust.domain,
        tier=trust.tier,
        score=trust.score,
        reasons=trust.reasons,
        https=trust.https,
        lookalike_of=trust.lookalike_of,
    )


# =========================================================================
# READ ENDPOINTS (Kill Chain)
# =========================================================================

def _read_auto_min_chars() -> int:
    try:
        return max(0, int(os.getenv("READ_AUTO_MIN_CHARS", "80")))
    except (TypeError, ValueError):
        return 80


def _crawl_rec_to_read_response(
    rec: dict,
    strategy_name: str,
    extra_tried: list[str] | None = None,
) -> ReadResponse:
    url = str(rec.get("url") or "")
    fetched_url = str(rec.get("fetched_url") or url)
    content = rec.get("content")
    return ReadResponse(
        url=url,
        fetched_url=fetched_url,
        derived_from=url if fetched_url and fetched_url != url else None,
        content=content,
        strategy=strategy_name,
        chars=int(rec.get("chars") or 0),
        cached=False,
        strategies_tried=(extra_tried or []) + [strategy_name],
        error=None if rec.get("success") else (rec.get("error") or "Crawl4AI extraction failed"),
        success=bool(rec.get("success")),
        trust=_trust_info(evaluate_trust(fetched_url, check_whois=False)) if fetched_url else None,
        requested_trust=_trust_info(evaluate_trust(url, check_whois=False)) if url else None,
    )


async def _persist_read_response(resp: ReadResponse) -> None:
    if content_cache and resp.content:
        try:
            if resp.success:
                await content_cache.set(resp.url, resp.content, resp.strategy or "crawl4ai", fetched_url=resp.fetched_url or resp.url)
        except Exception:
            pass
    if content_cache:
        try:
            await content_cache.log_fetch(
                resp.url, resp.strategy, resp.success,
                resp.chars, resp.strategies_tried, resp.error,
            )
        except Exception:
            pass


@app.get("/read", response_model=ReadResponse)
async def read_url(
    url: str = Query(..., description="URL to extract content from"),
    max_chars: int | None = Query(None, description="Max content length"),
    skip_cache: bool = Query(False, description="Bypass content cache"),
    engine: Literal["auto", "fast", "crawl4ai"] = Query("auto", description="Extraction backend: auto (kill chain with Crawl4AI fallback), fast (kill chain only), or crawl4ai"),
) -> ReadResponse:
    """Extract readable content from a URL via kill chain and/or Crawl4AI."""
    assert http_client is not None
    if engine == "crawl4ai":
        recs = await crawl_pages([url], max_chars=max_chars)
        resp = _crawl_rec_to_read_response(recs[0], "crawl4ai")
        await _persist_read_response(resp)
        return resp

    result = await kill_chain(
        http_client,
        url,
        searxng_url=SEARXNG_URL,
        content_cache=content_cache,
        max_chars=max_chars,
        skip_cache=skip_cache,
    )

    if content_cache:
        try:
            await content_cache.log_fetch(
                result.url, result.strategy, result.success,
                result.chars, result.strategies_tried, result.error,
            )
        except Exception:
            pass

    base_resp = ReadResponse(
        url=result.url,
        fetched_url=result.fetched_url,
        derived_from=result.derived_from,
        content=result.content,
        strategy=result.strategy,
        chars=result.chars,
        cached=result.cached,
        strategies_tried=result.strategies_tried,
        error=result.error,
        success=result.success,
        trust=_trust_info(result.trust),
        requested_trust=_trust_info(result.requested_trust),
    )
    if engine == "auto" and is_crawl4ai_configured():
        too_thin = not base_resp.success or (base_resp.chars or 0) < _read_auto_min_chars()
        if too_thin:
            recs = await crawl_pages([url], max_chars=max_chars)
            fallback = _crawl_rec_to_read_response(recs[0], "crawl4ai-fallback", list(base_resp.strategies_tried or []))
            if fallback.success:
                await _persist_read_response(fallback)
                return fallback
    return base_resp


@app.get("/providers/browser/fetch", response_model=BrowserFetchResponse)
async def browser_fetch(
    url: str = Query(..., description="URL to render and extract"),
    max_chars: int | None = Query(None, ge=200, le=50000, description="Max content length"),
    max_links: int | None = Query(None, ge=0, le=200, description="Max rendered links to return"),
    timeout_ms: int | None = Query(None, ge=1000, le=60000, description="Browser render timeout in milliseconds"),
) -> BrowserFetchResponse:
    """Render a safe page in an ephemeral browser context and extract text/links."""
    from app.browser_renderer import render_browser_page

    result = await render_browser_page(
        url,
        max_chars=max_chars,
        max_links=max_links,
        timeout_ms=timeout_ms,
    )
    if content_cache and result.success and result.content:
        fetched_url = result.final_url or result.url
        derived_from = result.url if fetched_url != result.url else None
        await content_cache.set(
            result.url,
            result.content,
            result.strategy,
            fetched_url=fetched_url,
            derived_from=derived_from,
        )
        await content_cache.log_fetch(
            result.final_url or result.url,
            result.strategy,
            result.success,
            result.chars,
            [result.strategy],
            result.error,
        )

    return BrowserFetchResponse(
        url=result.url,
        fetched_url=result.final_url or result.url,
        derived_from=result.url if result.final_url and result.final_url != result.url else None,
        final_url=result.final_url,
        title=result.title,
        content=result.content,
        chars=result.chars,
        links=[{"text": link.text, "url": link.url} for link in result.links],
        success=result.success,
        strategy=result.strategy,
        error=result.error,
        challenge_detected=result.challenge_detected,
        blocked_reason=result.blocked_reason,
        render_time_ms=result.render_time_ms,
        trust=_trust_info(result.trust),
        requested_trust=_trust_info(result.requested_trust),
    )


@app.post("/read/batch", response_model=BatchReadResponse)
async def read_batch(body: BatchReadRequest) -> BatchReadResponse:
    """Extract content from multiple URLs concurrently via kill chain / Crawl4AI."""
    assert http_client is not None

    if body.engine == "crawl4ai":
        budget = min(60.0, max(20.0, float(len(body.urls)) * 3.0))
        recs = await crawl_pages(body.urls, max_chars=body.max_chars, timeout_s=budget)
        read_responses = [_crawl_rec_to_read_response(rec, "crawl4ai") for rec in recs]
        for resp in read_responses:
            await _persist_read_response(resp)
    else:
        results = await kill_chain_batch(
            http_client,
            body.urls,
            searxng_url=SEARXNG_URL,
            content_cache=content_cache,
            max_chars=body.max_chars,
            max_concurrent=5,
        )
        read_responses = [
            ReadResponse(
                url=r.url,
                fetched_url=r.fetched_url,
                derived_from=r.derived_from,
                content=r.content,
                strategy=r.strategy,
                chars=r.chars,
                cached=r.cached,
                strategies_tried=r.strategies_tried,
                error=r.error,
                success=r.success,
                trust=_trust_info(r.trust),
                requested_trust=_trust_info(r.requested_trust),
            )
            for r in results
        ]
        if body.engine == "auto" and is_crawl4ai_configured():
            min_chars = _read_auto_min_chars()
            weak_indices = [i for i, r in enumerate(read_responses) if not r.success or (r.chars or 0) < min_chars]
            if weak_indices:
                weak_urls = [body.urls[i] for i in weak_indices]
                budget = min(60.0, max(20.0, float(len(weak_urls)) * 3.0))
                recs = await crawl_pages(weak_urls, max_chars=body.max_chars, timeout_s=budget)
                for idx, rec in zip(weak_indices, recs):
                    fallback = _crawl_rec_to_read_response(rec, "crawl4ai-fallback", list(read_responses[idx].strategies_tried or []))
                    if fallback.success:
                        read_responses[idx] = fallback
                        await _persist_read_response(fallback)

    if content_cache and body.engine != "crawl4ai":
        for r in results:
            await content_cache.log_fetch(
                r.url, r.strategy, r.success,
                r.chars, r.strategies_tried, r.error,
            )

    return BatchReadResponse(
        results=read_responses,
        total=len(read_responses),
        successful=sum(1 for r in read_responses if r.success),
        failed=sum(1 for r in read_responses if not r.success),
    )


@app.post("/crawl/site")
async def crawl_site_endpoint(body: CrawlSiteRequest) -> dict:
    """Depth-limited Crawl4AI crawl starting from a public URL."""
    if not is_safe_url(body.url):
        raise HTTPException(status_code=400, detail="Unsafe or non-public URL")
    if not is_crawl4ai_configured():
        raise HTTPException(status_code=503, detail="Crawl4AI service is not configured")
    return await crawl_site(
        body.url,
        max_depth=body.max_depth,
        max_pages=body.max_pages,
        max_chars=body.max_chars,
        include_external=body.include_external,
        css_selector=body.css_selector,
        extraction_schema=body.extraction_schema,
        strategy=body.strategy,
        page_timeout_ms=body.page_timeout_ms,
    )


@app.get("/proxy/status")
async def proxy_status() -> dict:
    """Read-only egress proxy status and optional backend availability (token auth).

    Never exposes proxy passwords or API keys. Intended for remote agents via MCP
    ``proxy_status`` to understand why fetches or searches may go direct/proxied.
    """
    cfg = public_egress_config(get_store().read_egress_config())
    cfg.pop("username", None)
    return {
        "proxy": cfg,
        "crawl4ai_configured": is_crawl4ai_configured(),
        "rerank_configured": bool(os.getenv("RERANK_BASE_URL", "").strip()),
        "rerank_default_enabled": is_rerank_available(None),
    }


# =========================================================================
# NEWS ENDPOINT
# =========================================================================

NEWS_ENGINES = "reuters,bing news,duckduckgo news"


@app.get("/news", response_model=NewsResponse)
async def news(
    q: str = Query(..., description="News search query"),
    count: int = Query(10, ge=1, le=50, description="Number of results"),
    engines: str | None = Query(None, description="Override news engines"),
) -> NewsResponse:
    """Search news across multiple news engines with deduplication."""
    start = time.time()

    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' cannot be empty")

    engine_selection = await _resolve_engine_selection(engines) if engines else None
    news_engines = engine_selection.value if engine_selection else NEWS_ENGINES
    if not engines and _disabled_engine_keys():
        disabled = _disabled_engine_keys()
        names = [
            name.strip()
            for name in NEWS_ENGINES.split(",")
            if name.strip() and _engine_key(name) not in disabled
        ]
        if names:
            news_engines = ",".join(names)
        else:
            # All dedicated news engines disabled: query enabled general pool
            # directly in one pass (avoids probing disabled news engines first).
            default_direct = await _default_search_engine_selection(query=q)
            if default_direct is not None:
                news_engines = default_direct.value

    upstream_responses: list[SearxngQueryResponse] = []
    try:
        # A category would add its other engines in SearXNG, overriding the
        # caller's explicit source choice and our bounded default pack.
        upstream = await _query_searxng(q, count * 3, engines=news_engines)
    except httpx.HTTPError as e:
        _record_searxng_error_attempt(news_engines, e, start)
        raise HTTPException(status_code=502, detail=f"SearXNG error: {e}")

    _record_searxng_attempt(news_engines, upstream)
    upstream_responses.append(upstream)

    # If dedicated news engines are disabled/unavailable (direct no-proxy
    # regions) or yield nothing, fall back to the enabled general pool rather
    # than returning a hard 503 to the caller.
    if not upstream.results and not engines:
        default_general = await _default_search_engine_selection(query=q)
        fallback_engines = default_general.value if default_general is not None else None
        if news_engines and fallback_engines == news_engines:
            fallback_engines = None  # Already queried (or default empty).
        try:
            fallback_up = await _query_searxng(q, count * 3, engines=fallback_engines)
            upstream_responses.append(fallback_up)
            upstream = SearxngQueryResponse(
                results=list(upstream.results) + list(fallback_up.results),
                response_time_ms=round((time.time() - start) * 1000, 1),
            )
        except httpx.HTTPError:
            pass

    # Deduplicate and build news results
    seen_urls: set[str] = set()
    results: list[NewsResult] = []

    for r in upstream.results:
        url = r.get("url", "")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        # Extract source from engine or URL
        source = None
        raw_engines = r.get("engines", [])
        if isinstance(raw_engines, str):
            raw_engines = [raw_engines]

        # Try to get source from the result metadata
        source = r.get("source", None)
        if not source:
            from urllib.parse import urlparse
            domain = urlparse(url).netloc.replace("www.", "")
            source = domain

        results.append(
            NewsResult(
                title=r.get("title", ""),
                url=url,
                snippet=r.get("content", r.get("snippet", "")),
                source=source,
                published=r.get("publishedDate", r.get("published_date", None)),
                engines=raw_engines,
                score=len(raw_engines) / 3.0,  # Simple multi-engine score
            )
        )

    # Sort by engine agreement, then recency
    results.sort(key=lambda x: x.score, reverse=True)
    results = results[:count]

    engines_used = list({e for r in results for eng in r.engines for e in ([eng] if isinstance(eng, str) else eng)})
    elapsed = round((time.time() - start) * 1000, 1)

    return NewsResponse(
        results=results,
        meta=SearchMeta(
            query=q,
            total=len(results),
            engines_used=engines_used,
            cached=False,
            response_time_ms=elapsed,
            **_upstream_metadata(*upstream_responses),
        ),
    )


# =========================================================================
# ADAPT ENDPOINTS (Evolver)
# =========================================================================

@app.post("/adapt/report")
async def adapt_report(body: AdaptReportRequest) -> dict:
    """Report a fetch failure for pattern analysis."""
    assert evolver is not None
    return evolver.report_failure(body.url, body.strategies_tried, body.error)


@app.get("/adapt/stats", response_model=AdaptStatsResponse)
async def adapt_stats(
    days: int = Query(7, ge=1, le=90, description="Analysis period in days"),
) -> AdaptStatsResponse:
    """View adaptation statistics — strategy effectiveness, failing domains, etc."""
    assert evolver is not None
    stats = evolver.get_adaptation_stats(days)
    return AdaptStatsResponse(**stats)


@app.post("/adapt/evolve", response_model=EvolveResponse)
async def adapt_evolve(
    days: int = Query(7, ge=1, le=90, description="Analysis period in days"),
) -> EvolveResponse:
    """Trigger self-improvement analysis. Returns recommendations."""
    assert evolver is not None
    result = evolver.evolve(days)
    return EvolveResponse(
        overall_health=result["overall_health"],
        stats_summary=result["stats_summary"],
        recommendations=result["recommendations"],
        existing_adapters=result["existing_adapters"],
    )


# =========================================================================
# JOBS ENDPOINT
# =========================================================================

def _parse_salary(text: str) -> tuple[int | None, int | None]:
    """Try to extract salary range from text."""
    patterns = [
        r"\$(\d{2,3})[,.]?(\d{3})[\s\-–]+\$?(\d{2,3})[,.]?(\d{3})",
        r"\$(\d{2,3})k[\s\-–]+\$?(\d{2,3})k",
        r"(\d{2,3})[,.]?(\d{3})\s*(?:to|-|–)\s*(\d{2,3})[,.]?(\d{3})",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            groups = m.groups()
            if len(groups) == 4:
                lo = int(groups[0]) * 1000 + int(groups[1])
                hi = int(groups[2]) * 1000 + int(groups[3])
                return lo, hi
            elif len(groups) == 2:
                return int(groups[0]) * 1000, int(groups[1]) * 1000
    return None, None


@app.get("/search/jobs", response_model=JobSearchResponse)
async def search_jobs(
    q: str = Query(..., description="Job search query"),
    location: str | None = Query(None, description="Job location"),
    salary_min: int | None = Query(None, description="Minimum salary filter"),
) -> JobSearchResponse:
    """Search for jobs across multiple job boards."""
    start = time.time()

    job_sites = [
        "site:linkedin.com/jobs",
        "site:indeed.com",
        "site:glassdoor.com",
        "site:ziprecruiter.com",
    ]
    location_str = f" {location}" if location else ""
    all_raw: list[dict] = []
    upstream_responses: list[SearxngQueryResponse] = []

    for site in job_sites:
        query = f"{q}{location_str} {site}"
        try:
            upstream = await _query_searxng(query, count=10)
        except httpx.HTTPError as exc:
            upstream = _upstream_error_response(exc)
        upstream_responses.append(upstream)
        all_raw.extend(upstream.results)

    results: list[JobResult] = []
    seen_urls: set[str] = set()

    for r in all_raw:
        url = r.get("url", "")
        if url in seen_urls or not url:
            continue
        seen_urls.add(url)

        snippet = r.get("content", r.get("snippet", ""))
        sal_min, sal_max = _parse_salary(snippet + " " + r.get("title", ""))

        if salary_min and sal_max and sal_max < salary_min:
            continue

        source = None
        for s in ["linkedin", "indeed", "glassdoor", "ziprecruiter"]:
            if s in url.lower():
                source = s.capitalize()
                break

        results.append(
            JobResult(
                title=r.get("title", ""),
                url=url,
                snippet=snippet,
                company=None,
                location=location,
                salary_min=sal_min,
                salary_max=sal_max,
                source=source,
            )
        )

    elapsed = round((time.time() - start) * 1000, 1)
    engines_used = []
    for r in all_raw:
        raw_engines = r.get("engines", [])
        if isinstance(raw_engines, str):
            raw_engines = [raw_engines]
        for engine in raw_engines:
            _append_unique(engines_used, engine)

    return JobSearchResponse(
        results=results,
        meta=SearchMeta(
            query=q,
            total=len(results),
            engines_used=engines_used,
            response_time_ms=elapsed,
            **_upstream_metadata(*upstream_responses),
        ),
    )


# =========================================================================
# SYSTEM ENDPOINTS
# =========================================================================

async def _readiness_status() -> HealthResponse:
    """Perform one bounded dependency check without issuing a search."""
    assert http_client is not None

    searxng_ok = False
    upstream = SearxngQueryResponse(results=[], upstream_status="unknown")

    try:
        resp = await http_client.get(f"{SEARXNG_URL}/healthz", timeout=5.0)
        searxng_ok = resp.status_code == 200
    except Exception as exc:
        upstream = _upstream_error_response(exc)

    if searxng_ok:
        upstream.upstream_status = "ok"

    upstream_meta = _upstream_metadata(upstream)
    status = "healthy" if searxng_ok else "degraded"

    try:
        c4 = await check_crawl4ai()
    except Exception:
        c4 = {"available": False, "status": "unreachable"}
    return HealthResponse(
        status=status,
        searxng_available=searxng_ok,
        # Compatibility field: readiness of the search dependency, not a live query.
        search_available=searxng_ok,
        version=VERSION,
        network_route=NETWORK_ROUTE,
        crawl4ai_available=bool(c4.get("available")),
        crawl4ai_status=str(c4.get("status") or "unknown"),
        **upstream_meta,
    )


@app.get("/live")
async def live() -> dict:
    """Cheap process liveness probe with no upstream calls."""
    return {"status": "alive", "version": VERSION, "network_route": NETWORK_ROUTE}


@app.get("/ready", response_model=HealthResponse)
async def ready():
    """Bounded dependency readiness probe; unusable dependencies return 503."""
    response = await _readiness_status()
    if response.status != "healthy":
        return JSONResponse(status_code=503, content=response.model_dump())
    return response


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Compatibility health route using the bounded readiness check."""
    return await _readiness_status()


@app.get("/providers/stats")
async def providers_stats() -> dict:
    """Return rolling in-memory stats for provider and SearXNG attempts."""
    providers = _provider_stats_snapshot()
    return {
        "total": len(providers),
        "telemetry_scope": "in-memory live attempts since process start",
        "known_direct_providers": providers_catalog(),
        "providers": providers,
    }


@app.get("/providers/health")
async def providers_health() -> dict:
    """Summarize provider health from recorded live attempts."""
    observed = _provider_stats_snapshot()
    rows_by_key = {
        _stats_key(row["source"], row["name"]): row
        for row in observed
    }

    providers: list[dict] = []
    for item in providers_catalog():
        key = _stats_key("provider", item["name"])
        providers.append(rows_by_key.pop(key, {
            "source": "provider",
            "name": item["name"],
            "engine_name": item["engine_name"],
            "health": "unknown",
            "attempts": 0,
            "successes": 0,
            "degraded": 0,
            "errors": 0,
            "empty": 0,
            "success_rate": 0.0,
            "empty_rate": 0.0,
            "error_rate": 0.0,
            "last_status": "unknown",
            "last_error": None,
            "last_attempt_at": None,
            "last_success_at": None,
        }))
    providers.extend(rows_by_key.values())

    attempted = [row for row in providers if row.get("attempts", 0) > 0]
    if not attempted:
        status = "unknown"
    elif any(row.get("health") == "error" for row in attempted):
        status = "degraded"
    elif any(row.get("health") == "degraded" for row in attempted):
        status = "degraded"
    else:
        status = "healthy"

    return {
        "status": status,
        "telemetry_scope": "in-memory live attempts since process start",
        "attempted": len(attempted),
        "total": len(providers),
        "providers": providers,
    }


async def _raw_searxng_engines() -> list[EngineInfo]:
    """Read the complete SearXNG engine catalog (including AgentSearch-disabled)."""
    assert http_client is not None
    try:
        resp = await http_client.get(f"{SEARXNG_URL}/config", timeout=5.0)
        resp.raise_for_status()
        data = resp.json()
        items = [
            EngineInfo(
                name=e.get("name", ""),
                shortcut=e.get("shortcut", ""),
                enabled=e.get("enabled", False),
                categories=e.get("categories", []),
            )
            for e in data.get("engines", [])
        ]
        items.extend(
            EngineInfo(
                name=str(spec["name"]),
                shortcut=str(spec["shortcut"]),
                enabled=True,
                categories=list(spec["categories"]),
            )
            for spec in CUSTOM_ENGINE_SPECS
        )
        return items
    except Exception:
        raise HTTPException(status_code=502, detail="Could not fetch engine list from SearXNG")


@app.get("/engines", response_model=list[EngineInfo])
async def engines() -> list[EngineInfo]:
    """List engines available to AgentSearch (after admin preferences)."""
    raw = await _raw_searxng_engines()
    disabled = _disabled_engine_keys()
    return [engine for engine in raw if _engine_key(engine.name) not in disabled]


# ---------------------------------------------------------------------------
# Admin panel (LAN-only)
# ---------------------------------------------------------------------------

from app.admin.crawl4ai import api_router as crawl4ai_admin_router, ui_router as crawl4ai_ui_router
app.include_router(admin_router)
app.include_router(crawl4ai_admin_router)
app.include_router(crawl4ai_ui_router)
# Remote MCP (Streamable HTTP, stateless) for clients that cannot run the
# stdio agent-search-mcp bridge locally. Protected by the Bearer auth above.
# Exact routes for both "/mcp" and "/mcp/" avoid Starlette's 307 slash redirect.
app.router.routes.append(Route(
    "/mcp", endpoint=mcp_http_app, methods=["GET", "POST", "DELETE", "OPTIONS"],
    name="mcp-http", include_in_schema=False,
))
app.router.routes.append(Route(
    "/mcp/", endpoint=mcp_http_app, methods=["GET", "POST", "DELETE", "OPTIONS"],
    name="mcp-http-slash", include_in_schema=False,
))

_WEB_DIR = Path(__file__).parent / "web"


class _RevalidatingStaticFiles(StaticFiles):
    """Serve admin assets with Cache-Control: no-cache so upgrades take effect immediately."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


if (_WEB_DIR / "assets").is_dir():
    app.mount(
        "/web/assets",
        _RevalidatingStaticFiles(directory=str(_WEB_DIR / "assets")),
        name="admin-web-assets",
    )


@app.get("/web", include_in_schema=False)
@app.get("/web/", include_in_schema=False)
async def admin_web_index():
    index = _WEB_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="Admin UI is not installed")
    html = index.read_text(encoding="utf-8")
    assets = _WEB_DIR / "assets"
    for name in ("style.css", "app.js"):
        asset = assets / name
        if asset.exists():
            version = int(asset.stat().st_mtime)
            html = re.sub(
                rf"/web/assets/{re.escape(name)}(?:\?v=\d+)?",
                f"/web/assets/{name}?v={version}",
                html,
            )
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
