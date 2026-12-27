"""Optional local reranker client (OpenAI/Jina-style /v1/rerank, llama.cpp /rerank).

The reranker is always optional and non-fatal to search: any configuration
absence, timeout, non-200 response, or malformed body returns ``None`` so the
caller keeps the existing heuristic ranking order.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx

from app.models import SearchResult


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def rerank_base_url() -> str:
    return os.getenv("RERANK_BASE_URL", "").strip().rstrip("/")


def is_rerank_available(request_enabled: bool | None = None) -> bool:
    if not rerank_base_url():
        return False
    if request_enabled is not None:
        return bool(request_enabled)
    return _env_bool("RERANK_DEFAULT", True)


def recall_size_for(count: int, request_enabled: bool | None) -> int:
    if not is_rerank_available(request_enabled):
        return count
    default_recall = max(int(count) * 2, 12)
    raw = int(os.getenv("RERANK_RECALL_SIZE", str(default_recall)) or default_recall)
    return min(max(raw, int(count)), 80)


def _candidate_urls(base: str) -> list[str]:
    if base.endswith("/v1"):
        return [f"{base}/rerank"]
    return [f"{base}/v1/rerank", f"{base}/rerank"]


def _parse_scores(payload: Any, doc_count: int) -> list[tuple[int, float]] | None:
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        items = payload["results"]
    elif isinstance(payload, list):
        items = payload
    else:
        return None

    scored: list[tuple[int, float]] = []
    seen: set[int] = set()
    for item in items:
        if not isinstance(item, dict) or "index" not in item:
            continue
        try:
            idx = int(item["index"])
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= doc_count or idx in seen:
            continue
        raw_score = item.get("relevance_score", item.get("score"))
        if raw_score is None:
            continue
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            continue
        seen.add(idx)
        scored.append((idx, score))

    if doc_count and not scored:
        return None
    # Deterministic descending sort regardless of upstream ordering quirks.
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored


async def rerank_texts(
    query: str,
    documents: list[str],
    *,
    top_n: int | None = None,
    client_factory: Any | None = None,
) -> list[tuple[int, float]] | None:
    """Return sorted (doc_index, score) pairs, or None when rerank is unavailable."""
    base = rerank_base_url()
    if not base or not documents:
        return None
    limit = min(int(top_n or len(documents)), len(documents))
    payload: dict[str, Any] = {"query": query, "documents": documents, "top_n": limit}
    model = os.getenv("RERANK_MODEL", "").strip()
    if model:
        payload["model"] = model

    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = os.getenv("RERANK_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        timeout_s = min(max(float(os.getenv("RERANK_TIMEOUT", "15.0")), 0.5), 60.0)
    except (TypeError, ValueError):
        timeout_s = 15.0

    factory = client_factory or httpx.AsyncClient

    async def _run() -> list[tuple[int, float]] | None:
        async with factory(timeout=timeout_s, trust_env=False) as client:
            for url in _candidate_urls(base):
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                except httpx.TimeoutException:
                    raise
                except Exception:
                    continue
                if resp.status_code == 404 and url != _candidate_urls(base)[-1]:
                    continue
                if resp.status_code != 200:
                    return None
                try:
                    body = resp.json()
                except Exception:
                    return None
                return _parse_scores(body, len(documents))
    try:
        return await asyncio.wait_for(_run(), timeout=timeout_s + 0.5)
    except Exception:
        return None


async def apply_rerank(
    query: str,
    candidates: list[SearchResult],
    count: int,
    request_enabled: bool | None = None,
) -> tuple[list[SearchResult], bool, float]:
    """Rerank candidate results and slice to ``count``. Falls back to heuristic order."""
    enabled = is_rerank_available(request_enabled)
    if not enabled or len(candidates) <= 1:
        return candidates[:count], False, 0.0

    pool = candidates[:recall_size_for(count, request_enabled)]
    try:
        doc_chars = min(max(int(os.getenv("RERANK_DOC_MAX_CHARS", "400")), 80), 2000)
    except (TypeError, ValueError):
        doc_chars = 400
    texts = [f"{r.title}\n{r.snippet}".strip()[:doc_chars] for r in pool]
    start = time.monotonic()
    scores = await rerank_texts(query, texts, top_n=min(count, len(pool)))
    elapsed_ms = round((time.monotonic() - start) * 1000, 1)
    if scores is None:
        return candidates[:count], False, elapsed_ms

    final: list[SearchResult] = []
    for idx, sc in scores[:count]:
        item = pool[idx]
        item.score = round(float(sc), 4)
        item.position = len(final) + 1
        final.append(item)
    if not final:
        return candidates[:count], False, elapsed_ms
    return final, True, elapsed_ms
