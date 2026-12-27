"""Optional Crawl4AI backend client for read/crawl tools.

Talks to the local ``crawl4ai`` container over its authenticated HTTP API.
Always connects directly (``trust_env=False``) so internal traffic never goes
through the egress proxy. Enforces SSRF safety on target URLs (public addresses
only, via ``killchain.is_safe_url``) and only sends sandbox-permitted
``CrawlerRunConfig`` parameters so Crawl4AI's untrusted-request filter accepts
them. Raw HTML / screenshots / network logs are never returned to callers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

import httpx

from app.killchain import is_safe_url

logger = logging.getLogger("agentsearch.crawl_client")

_ALLOWED_EXTRACTION_TYPES = {"JsonCssExtractionStrategy", "JsonXPathExtractionStrategy"}
_HEALTH_CACHE_TTL = 15.0
_health_cache: tuple[float, dict[str, Any]] | None = None


def crawl4ai_base_url() -> str:
    return os.getenv("CRAWL4AI_BASE_URL", "").strip().rstrip("/")


def is_crawl4ai_configured() -> bool:
    return bool(crawl4ai_base_url())


def _token() -> str:
    return os.getenv("CRAWL4AI_API_TOKEN", "").strip()


def _read_timeout_s() -> float:
    try:
        return min(max(float(os.getenv("CRAWL4AI_READ_TIMEOUT", "25")), 5.0), 60.0)
    except (TypeError, ValueError):
        return 25.0


def _crawl_timeout_s() -> float:
    try:
        return min(max(float(os.getenv("CRAWL4AI_CRAWL_TIMEOUT", "75")), 15.0), 110.0)
    except (TypeError, ValueError):
        return 75.0


async def check_crawl4ai(*, force: bool = False) -> dict[str, Any]:
    """Bounded, briefly cached health check of the optional Crawl4AI service."""
    global _health_cache
    base = crawl4ai_base_url()
    if not base:
        return {"available": False, "status": "not_configured", "version": None}

    now = time.monotonic()
    if not force and _health_cache and now - _health_cache[0] < _HEALTH_CACHE_TTL:
        return dict(_health_cache[1])

    result: dict[str, Any] = {"available": False, "status": "unreachable", "version": None}
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            resp = await client.get(f"{base}/health")
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    result["version"] = data.get("version")
                result["available"] = True
                result["status"] = "ok"
    except Exception as exc:
        logger.debug("Crawl4AI health check failed: %s", type(exc).__name__)

    _health_cache = (now, dict(result))
    return result


def _build_run_config(
    *,
    page_timeout_ms: int,
    css_selector: str | None = None,
    extraction_schema: dict[str, Any] | None = None,
    deep_crawl_strategy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Only fields present in Crawl4AI UNTRUSTED_FIELD_ALLOWLIST["CrawlerRunConfig"].
    params: dict[str, Any] = {
        "cache_mode": "bypass",
        "word_count_threshold": 1,
        "page_timeout": max(1000, min(int(page_timeout_ms), 60000)),
        "wait_until": "domcontentloaded",
        "remove_consent_popups": True,
    }
    if css_selector and css_selector.strip():
        params["css_selector"] = css_selector.strip()[:500]
    if extraction_schema and isinstance(extraction_schema, dict):
        ext_type = str(extraction_schema.get("type") or "JsonCssExtractionStrategy")
        schema = extraction_schema.get("schema")
        if ext_type not in _ALLOWED_EXTRACTION_TYPES or not isinstance(schema, dict):
            raise ValueError("extraction_schema requires type JsonCssExtractionStrategy/JsonXPathExtractionStrategy and a schema object")
        params["extraction_strategy"] = {"type": ext_type, "params": {"schema": schema}}
    if deep_crawl_strategy:
        params["deep_crawl_strategy"] = deep_crawl_strategy
    return {"type": "CrawlerRunConfig", "params": params}


def _extract_markdown(item: dict[str, Any]) -> str:
    md = item.get("markdown")
    if isinstance(md, dict):
        return str(md.get("raw_markdown") or md.get("fit_markdown") or "").strip()
    if isinstance(md, str):
        return md.strip()
    return ""


def _extract_structured(item: dict[str, Any]) -> Any:
    raw = item.get("extracted_content")
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except (ValueError, TypeError):
                pass
    return raw


def _item_to_record(item: dict[str, Any], original_url: str, max_chars: int | None) -> dict[str, Any]:
    content = _extract_markdown(item)
    extracted = _extract_structured(item)
    if not content and extracted is not None:
        content = extracted if isinstance(extracted, str) else json.dumps(extracted, ensure_ascii=False)
    if max_chars and max_chars > 0 and len(content) > max_chars:
        content = content[:max_chars]
    final_url = item.get("redirected_url") or item.get("url") or original_url
    success = bool(item.get("success")) and bool(content or extracted is not None)
    return {
        "url": original_url,
        "fetched_url": final_url if final_url != original_url else "",
        "title": (item.get("metadata") or {}).get("title") if isinstance(item.get("metadata"), dict) else None,
        "content": content or None,
        "chars": len(content or ""),
        "success": success,
        "status_code": item.get("status_code"),
        "error": None if success else (item.get("error_message") or "Crawl4AI returned no content"),
        "extracted_content": extracted,
    }


def _failure_record(url: str, message: str) -> dict[str, Any]:
    return {
        "url": url,
        "fetched_url": "",
        "title": None,
        "content": None,
        "chars": 0,
        "success": False,
        "status_code": None,
        "error": message,
        "extracted_content": None,
    }


async def crawl_pages(
    urls: list[str],
    *,
    max_chars: int | None = None,
    page_timeout_ms: int = 20000,
    timeout_s: float | None = None,
    css_selector: str | None = None,
    extraction_schema: dict[str, Any] | None = None,
    client_factory: Any | None = None,
) -> list[dict[str, Any]]:
    """Crawl a list of URLs via Crawl4AI and return records aligned with ``urls``."""
    base = crawl4ai_base_url()
    if not base or not urls:
        return [_failure_record(u, "Crawl4AI is not configured" if not base else "empty url list") for u in urls]

    results: list[dict[str, Any] | None] = [None] * len(urls)
    safe_indices: list[int] = []
    safe_urls: list[str] = []
    for i, u in enumerate(urls):
        if not is_safe_url(u):
            results[i] = _failure_record(u, "Unsafe or non-public URL rejected")
        else:
            safe_indices.append(i)
            safe_urls.append(u)

    budget = timeout_s if timeout_s is not None else _read_timeout_s()
    budget = max(5.0, min(float(budget), 120.0))
    payload = {
        "urls": safe_urls,
        "crawler_config": _build_run_config(
            page_timeout_ms=page_timeout_ms,
            css_selector=css_selector,
            extraction_schema=extraction_schema,
        ),
    }
    headers: dict[str, str] = {}
    tok = _token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    factory = client_factory or httpx.AsyncClient
    try:
        async with factory(timeout=httpx.Timeout(budget, connect=8.0), trust_env=False, headers=headers) as client:
            resp = await client.post(f"{base}/crawl", json=payload)
            if resp.status_code != 200:
                for idx in safe_indices:
                    results[idx] = _failure_record(urls[idx], f"Crawl4AI HTTP {resp.status_code}: {resp.text[:200]}")
            else:
                body = resp.json()
                items = body.get("results") if isinstance(body, dict) else None
                items = items if isinstance(items, list) else []
                by_url: dict[str, list[dict[str, Any]]] = {}
                for item in items:
                    if isinstance(item, dict) and item.get("url"):
                        by_url.setdefault(str(item["url"]), []).append(item)
                for pos, idx in enumerate(safe_indices):
                    orig = safe_urls[pos]
                    item = None
                    if by_url.get(orig):
                        item = by_url[orig].pop(0)
                    elif not by_url and pos < len(items) and isinstance(items[pos], dict):
                        item = items[pos]
                    if item is None:
                        results[idx] = _failure_record(orig, "No result returned by Crawl4AI")
                    else:
                        results[idx] = _item_to_record(item, orig, max_chars)
    except Exception as exc:
        msg = f"Crawl4AI request failed ({type(exc).__name__})"
        for idx in safe_indices:
            if results[idx] is None:
                results[idx] = _failure_record(urls[idx], msg)

    return [r if r is not None else _failure_record(urls[i], "Unknown error") for i, r in enumerate(results)]


async def crawl_site(
    url: str,
    *,
    max_depth: int = 1,
    max_pages: int = 10,
    max_chars: int = 4000,
    include_external: bool = False,
    css_selector: str | None = None,
    extraction_schema: dict[str, Any] | None = None,
    strategy: str = "bfs",
    page_timeout_ms: int = 15000,
    timeout_s: float | None = None,
    client_factory: Any | None = None,
) -> dict[str, Any]:
    """Depth-limited site crawl using BFSDeepCrawlStrategy/DFSDeepCrawlStrategy.

    Requires ``CRAWL4AI_ALLOW_DEEP_CRAWL=true`` on the Crawl4AI service (enabled
    in docker-compose.yml). Even with that flag on, Crawl4AI's untrusted-request
    sandbox still blocks dangerous fields and non-allowlisted strategy types.
    """
    base = crawl4ai_base_url()
    if not base:
        return {"success": False, "url": url, "error": "Crawl4AI is not configured", "results": []}
    if not is_safe_url(url):
        return {"success": False, "url": url, "error": "Unsafe or non-public URL rejected", "results": []}

    depth = max(0, min(int(max_depth), 3))
    pages = max(1, min(int(max_pages), 30))
    strategy_type = "DFSDeepCrawlStrategy" if str(strategy).lower() == "dfs" else "BFSDeepCrawlStrategy"
    deep_strategy = {
        "type": strategy_type,
        "params": {
            "max_depth": depth,
            "max_pages": pages,
            "include_external": bool(include_external),
        },
    }
    payload = {
        "urls": [url],
        "crawler_config": _build_run_config(
            page_timeout_ms=page_timeout_ms,
            css_selector=css_selector,
            extraction_schema=extraction_schema,
            deep_crawl_strategy=deep_strategy,
        ),
    }
    headers: dict[str, str] = {}
    tok = _token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    budget = timeout_s if timeout_s is not None else _crawl_timeout_s()
    budget = max(10.0, min(float(budget), 110.0))
    factory = client_factory or httpx.AsyncClient
    started = time.monotonic()
    try:
        async with factory(timeout=httpx.Timeout(budget, connect=8.0), trust_env=False, headers=headers) as client:
            resp = await asyncio.wait_for(client.post(f"{base}/crawl", json=payload), timeout=budget + 5)
            if resp.status_code != 200:
                return {
                    "success": False, "url": url, "strategy": strategy_type,
                    "max_depth": depth, "max_pages": pages,
                    "pages_crawled": 0, "pages_succeeded": 0,
                    "error": f"Crawl4AI HTTP {resp.status_code}: {resp.text[:300]}",
                    "results": [],
                }
            body = resp.json()
            items = body.get("results") if isinstance(body, dict) else []
            items = items if isinstance(items, list) else []
            out_items: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                rec = _item_to_record(item, str(item.get("url") or url), max_chars)
                dispatch = item.get("dispatch_result") or {}
                out_items.append({
                    "url": rec["fetched_url"] or rec["url"],
                    "title": rec["title"],
                    "depth": dispatch.get("depth") if isinstance(dispatch, dict) else None,
                    "status_code": rec["status_code"],
                    "success": rec["success"],
                    "chars": rec["chars"],
                    "content": rec["content"],
                    "extracted_content": rec["extracted_content"] if extraction_schema else None,
                    "error": rec["error"],
                })
            ok_pages = sum(1 for p in out_items if p["success"])
            return {
                "success": ok_pages > 0,
                "url": url,
                "strategy": strategy_type,
                "max_depth": depth,
                "max_pages": pages,
                "pages_crawled": len(out_items),
                "pages_succeeded": ok_pages,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                "server_processing_time_s": body.get("server_processing_time_s") if isinstance(body, dict) else None,
                "error": None if ok_pages else "No pages were successfully extracted",
                "results": out_items,
            }
    except Exception as exc:
        return {
            "success": False, "url": url, "strategy": strategy_type,
            "max_depth": depth, "max_pages": pages,
            "pages_crawled": 0, "pages_succeeded": 0,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "error": f"Crawl4AI crawl failed ({type(exc).__name__})",
            "results": [],
        }
