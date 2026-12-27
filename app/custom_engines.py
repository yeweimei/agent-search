"""AgentSearch-native optional search engines that do not run inside SearXNG.

Two engines are provided:
* ``baidu-direct``: direct HTTP fetching of Baidu HTML with TLS fingerprint
  impersonation, cookie warmup, strict rate limiting, and a circuit breaker
  that cools down automatically when Baidu serves a CAPTCHA page.
* ``quark``: rendered search through the internal browser worker (``/search``),
  inheriting the worker's concurrency cap and cooldown behavior.

Both engines are registered in the AgentSearch engine catalog (``/engines``,
admin engine preferences) but are deliberately excluded from the unrequested
default search pool.  Callers opt in with ``engines=baidu-direct,quark`` (or one
of them mixed with SearXNG engines).
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.fetch_policy import is_safe_url

BAIDU_DIRECT_NAME = "baidu-direct"
QUARK_NAME = "quark"
CUSTOM_ENGINE_NAMES = frozenset({BAIDU_DIRECT_NAME, QUARK_NAME})

CUSTOM_ENGINE_SPECS: tuple[dict[str, Any], ...] = (
    {"name": BAIDU_DIRECT_NAME, "shortcut": "bd", "categories": ["general"]},
    {"name": QUARK_NAME, "shortcut": "qk", "categories": ["general"]},
)

_BAIDU_HOME_URL = "https://www.baidu.com/"
_BAIDU_SEARCH_URL = "https://www.baidu.com/s"
_BAIDU_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _float_env(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, value))


@dataclass
class CustomEngineResult:
    results: list[dict] = field(default_factory=list)
    error: str | None = None


class BaiduCooldownError(RuntimeError):
    """Baidu is cooling down after anti-bot verification responses."""


def _looks_like_captcha(html_text: str) -> bool:
    match = _TITLE_RE.search(html_text or "")
    title = (match.group(1).strip() if match else "")
    if "安全验证码" in title or "安全验证" in title:
        return True
    return len(html_text) < 20000 and ("安全验证码" in html_text[:8000]) and ' mu="' not in html_text


def parse_baidu_html(html_text: str, limit: int = 10) -> list[dict]:
    """Extract organic result cards from Baidu HTML using their real ``mu`` URL."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    rows: list[dict] = []
    seen: set[str] = set()
    for box in soup.find_all("div", attrs={"mu": True}):
        url = str(box.get("mu") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or url in seen:
            continue
        host = (parsed.hostname or "").lower()
        if host == "image.baidu.com":
            continue
        title_node = box.select_one("h3 a") or box.select_one("h3")
        if title_node is None:
            continue
        title = " ".join(title_node.get_text(" ", strip=True).split())[:500]
        if not title or len(url) > 4096 or not is_safe_url(url):
            continue
        text = " ".join(box.get_text(" ", strip=True).split())
        snippet = text[len(title):].strip() if text.startswith(title) else text
        seen.add(url)
        rows.append({
            "title": title,
            "url": url,
            "content": snippet[:600],
            "engines": [BAIDU_DIRECT_NAME],
        })
        if len(rows) >= max(1, min(int(limit or 10), 30)):
            break
    return rows


class BaiduDirectClient:
    """Thread-safe, rate-limited Baidu HTTP client with cooldown circuit breaker."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] | None = None,
        min_interval: float | None = None,
        cooldown_seconds: float | None = None,
        timeout_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._session_factory = session_factory or self._default_session
        self.min_interval = (
            min_interval if min_interval is not None
            else _float_env("BAIDU_DIRECT_MIN_INTERVAL", 4.0, 1.0, 60.0)
        )
        self.cooldown_seconds = (
            cooldown_seconds if cooldown_seconds is not None
            else _float_env("BAIDU_DIRECT_COOLDOWN", 900.0, 30.0, 86400.0)
        )
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None
            else _float_env("BAIDU_DIRECT_TIMEOUT", 8.0, 2.0, 30.0)
        )
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._session: Any | None = None
        self._last_request_at = 0.0
        self._blocked_until = 0.0

    @staticmethod
    def _default_session():
        from curl_cffi import requests as creq

        return creq.Session(impersonate="chrome131", trust_env=False, proxies={})

    def _close_session(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    def _throttle(self) -> None:
        elapsed = self._clock() - self._last_request_at
        wait = self.min_interval - elapsed
        if self._last_request_at and wait > 0:
            self._sleep(wait)
        self._last_request_at = self._clock()

    def _warmup_locked(self) -> None:
        self._throttle()
        self._session.get(_BAIDU_HOME_URL, headers={"User-Agent": _BAIDU_UA}, timeout=self.timeout_seconds)

    def _fetch_once_locked(self, query: str, page: int = 1) -> str:
        self._throttle()
        resp = self._session.get(
            _BAIDU_SEARCH_URL,
            params={"wd": query, "pn": max(0, (int(page) - 1) * 10)},
            headers={"User-Agent": _BAIDU_UA, "Referer": _BAIDU_HOME_URL},
            timeout=self.timeout_seconds,
        )
        if int(getattr(resp, "status_code", 0) or 0) != 200:
            raise RuntimeError(f"Baidu returned HTTP {getattr(resp, 'status_code', '?')}")
        return str(resp.text)

    def _search_sync(self, query: str, count: int, page: int = 1) -> list[dict]:
        with self._lock:
            now = self._clock()
            if now < self._blocked_until:
                remaining = max(1, int(self._blocked_until - now))
                raise BaiduCooldownError(f"Baidu anti-bot cooldown active ({remaining}s remaining)")

            last_exc: Exception | None = None
            for attempt in (0, 1):
                try:
                    if self._session is None:
                        self._session = self._session_factory()
                        self._warmup_locked()
                    html_text = self._fetch_once_locked(query, page=page)
                    if not _looks_like_captcha(html_text):
                        return parse_baidu_html(html_text, limit=count)
                    # First CAPTCHA: drop cookies/session and retry once after warmup.
                    self._close_session()
                    last_exc = BaiduCooldownError("Baidu returned CAPTCHA verification page")
                except BaiduCooldownError as exc:
                    last_exc = exc
                    self._close_session()
                except Exception as exc:
                    last_exc = exc
                    self._close_session()
                    # Network/protocol error: do not immediately hammer a second time in this call.
                    break

            self._blocked_until = self._clock() + self.cooldown_seconds
            raise BaiduCooldownError(
                f"Baidu unavailable ({str(last_exc or 'error')[:120]}); cooling down for {int(self.cooldown_seconds)}s"
            ) from last_exc

    async def search(self, query: str, count: int = 10, page: int = 1) -> list[dict]:
        return await asyncio.to_thread(self._search_sync, query, count, page)

    def status(self) -> dict:
        now = self._clock()
        remaining = max(0, int(self._blocked_until - now)) if self._blocked_until > now else 0
        return {
            "cooldown_remaining_s": remaining,
            "cooldown_seconds": int(self.cooldown_seconds),
            "min_interval_s": self.min_interval,
            "timeout_s": self.timeout_seconds,
        }


_baidu_client: BaiduDirectClient | None = None
_baidu_client_lock = threading.Lock()


def get_baidu_client() -> BaiduDirectClient:
    global _baidu_client
    if _baidu_client is None:
        with _baidu_client_lock:
            if _baidu_client is None:
                _baidu_client = BaiduDirectClient()
    return _baidu_client


async def query_custom_engine(name: str, query: str, count: int = 10, page: int = 1) -> CustomEngineResult:
    """Run one AgentSearch-native custom engine and return normalized results/errors."""
    normalized = " ".join(str(name).strip().lower().split())
    limit = max(1, min(int(count or 10), 30))

    if normalized == BAIDU_DIRECT_NAME:
        try:
            rows = await get_baidu_client().search(query, limit, page=max(1, int(page or 1)))
            return CustomEngineResult(results=rows[:limit])
        except BaiduCooldownError as exc:
            return CustomEngineResult(error=str(exc)[:200])
        except Exception as exc:
            return CustomEngineResult(error=f"Baidu request failed ({type(exc).__name__}): {str(exc)[:120]}")

    if normalized == QUARK_NAME:
        from app.search_providers import browser_discovery_available, browser_search_request

        if not browser_discovery_available():
            return CustomEngineResult(error="Browser discovery worker is not configured")
        try:
            data = await browser_search_request(QUARK_NAME, query, min(max(limit, 10), 20))
        except Exception as exc:
            return CustomEngineResult(error=f"Quark browser worker failed ({type(exc).__name__}): {str(exc)[:120]}")
        if not data.get("success"):
            reason = data.get("error") or data.get("blocked_reason") or "Quark search returned no usable results"
            return CustomEngineResult(error=str(reason)[:200])
        rows = [
            {
                "title": str(row["title"]),
                "url": str(row["url"]),
                "content": str(row.get("content") or ""),
                "engines": [QUARK_NAME],
            }
            for row in (data.get("search_results") or [])[:limit]
        ]
        return CustomEngineResult(results=rows)

    return CustomEngineResult(error=f"Unknown custom engine: {name}")



def custom_engines_status() -> dict:
    """Read-only runtime status for admin monitoring (no secrets)."""
    if _baidu_client is not None:
        baidu = _baidu_client.status()
    else:
        baidu = {
            "cooldown_remaining_s": 0,
            "cooldown_seconds": int(_float_env("BAIDU_DIRECT_COOLDOWN", 900.0, 30.0, 86400.0)),
            "min_interval_s": _float_env("BAIDU_DIRECT_MIN_INTERVAL", 4.0, 1.0, 30.0),
            "timeout_s": _float_env("BAIDU_DIRECT_TIMEOUT", 8.0, 2.0, 30.0),
        }
    return {"baidu-direct": baidu}
