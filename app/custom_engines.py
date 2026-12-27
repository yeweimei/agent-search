"""AgentSearch-native optional search engines that do not run inside SearXNG.

Four engines are provided:
* ``baidu-direct``: direct HTTP fetching of Baidu HTML with TLS fingerprint
  impersonation, cookie warmup, strict rate limiting, and a circuit breaker
  that cools down automatically when Baidu serves a CAPTCHA page.
* ``shenma-direct``: direct HTTP fetching of Shenma mobile search (``m.sm.cn``)
  HTML with TLS fingerprint impersonation, strict rate limiting, and a circuit
  breaker that cools down automatically when Shenma serves a CAPTCHA page.
* ``toutiao-direct``: direct HTTP fetching of Toutiao search (``so.toutiao.com``)
  SSR flow JSON cards with URL redirect unwrapping, rate limiting and cooldown.
* ``quark``: rendered search through the internal browser worker (``/search``),
  inheriting the worker's concurrency cap and cooldown behavior.

All engines are registered in the AgentSearch engine catalog (``/engines``,
admin engine preferences).  ``baidu-direct``, ``shenma-direct`` and
``toutiao-direct`` join the language-aware default pool for CJK queries;
``quark`` stays explicit-only.  Callers opt in explicitly with
``engines=baidu-direct``, ``engines=shenma-direct``, ``engines=toutiao-direct``
or ``engines=quark`` (or mix them with SearXNG engines).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from app.fetch_policy import is_safe_url

BAIDU_DIRECT_NAME = "baidu-direct"
SHENMA_DIRECT_NAME = "shenma-direct"
TOUTIAO_DIRECT_NAME = "toutiao-direct"
QUARK_NAME = "quark"
CUSTOM_ENGINE_NAMES = frozenset({
    BAIDU_DIRECT_NAME,
    SHENMA_DIRECT_NAME,
    TOUTIAO_DIRECT_NAME,
    QUARK_NAME,
})
# Custom engines that may join the automatic language-aware default pool.
AUTO_POOL_CUSTOM_ENGINES = frozenset({
    BAIDU_DIRECT_NAME,
    SHENMA_DIRECT_NAME,
    TOUTIAO_DIRECT_NAME,
})

CUSTOM_ENGINE_SPECS: tuple[dict[str, Any], ...] = (
    {"name": BAIDU_DIRECT_NAME, "shortcut": "bd", "categories": ["general"]},
    {"name": SHENMA_DIRECT_NAME, "shortcut": "sm", "categories": ["general"]},
    {"name": TOUTIAO_DIRECT_NAME, "shortcut": "td", "categories": ["general"]},
    {"name": QUARK_NAME, "shortcut": "qk", "categories": ["general"]},
)

_BAIDU_HOME_URL = "https://www.baidu.com/"
_BAIDU_SEARCH_URL = "https://www.baidu.com/s"
_BAIDU_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TT_SEARCH_URL = "https://so.toutiao.com/search"
_TT_HOME_URL = "https://so.toutiao.com/"
_TT_UA = _BAIDU_UA
_TT_FLOW_MARKER = "T.qf || T.flow) && (T.qf || T.flow).call(T,"
_TT_PAGE_SIZE = 10
_TT_CAPTCHA_MARKERS = ("验证码", "安全验证", "访问异常", "人机验证", "captcha")
_SM_HOME_URL = "https://m.sm.cn/"
_SM_SEARCH_URL = "https://m.sm.cn/s"
_SM_UA = _BAIDU_UA
_SM_CAPTCHA_MARKERS = ("验证码", "安全验证", "访问异常", "人机验证", "captcha")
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


def _normalize_space(text: str) -> str:
    return " ".join((text or "").split())


def parse_shenma_html(html_text: str, limit: int = 10) -> list[dict]:
    """Extract organic result cards from Shenma mobile search (m.sm.cn) HTML."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    rows: list[dict] = []
    seen: set[str] = set()
    for card in soup.select("div.qk-card"):
        link = card.select_one("a.qk-link-wrapper")
        if link is None:
            continue
        url = str(link.get("href") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or url in seen:
            continue
        host = (parsed.hostname or "").lower()
        if host == "sm.cn" or host.endswith(".sm.cn") or host == "quark.cn" or host.endswith(".quark.cn"):
            # Internal cards such as "其他人还搜了" or in-site recommendations.
            continue
        title_node = card.select_one(".qk-title-text") or card.select_one(".qk-title")
        if title_node is None:
            continue
        # Join without a separator before whitespace normalization so <em>
        # highlights inside CJK/ASCII words do not gain extra spaces.
        title = _normalize_space(title_node.get_text(""))[:500]
        if not title or len(url) > 4096 or not is_safe_url(url):
            continue
        para = card.select_one(".qk-paragraph")
        snippet = _normalize_space(para.get_text("")) if para else ""
        if snippet.startswith(title):
            snippet = snippet[len(title):].strip()
        seen.add(url)
        rows.append({
            "title": title,
            "url": url,
            "content": snippet[:600],
            "engines": [SHENMA_DIRECT_NAME],
        })
        if len(rows) >= max(1, min(int(limit or 10), 30)):
            break
    return rows


def _looks_like_shenma_captcha(html_text: str, final_url: str = "") -> bool:
    if "qk-card" in (html_text or ""):
        return False
    if "captcha" in (final_url or "").lower():
        return True
    match = _TITLE_RE.search(html_text or "")
    title = (match.group(1).strip() if match else "")
    return any(marker in title.lower() if marker.isascii() else marker in title for marker in _SM_CAPTCHA_MARKERS)


class ShenmaCooldownError(RuntimeError):
    """Shenma (m.sm.cn) is cooling down after anti-bot verification responses."""


class ShenmaDirectClient:
    """Thread-safe, rate-limited Shenma HTTP client with cooldown circuit breaker."""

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
            else _float_env("SHENMA_DIRECT_MIN_INTERVAL", 2.0, 1.0, 60.0)
        )
        self.cooldown_seconds = (
            cooldown_seconds if cooldown_seconds is not None
            else _float_env("SHENMA_DIRECT_COOLDOWN", 600.0, 30.0, 86400.0)
        )
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None
            else _float_env("SHENMA_DIRECT_TIMEOUT", 8.0, 2.0, 30.0)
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

    def _fetch_once_locked(self, query: str, page: int = 1) -> tuple[str, str]:
        self._throttle()
        params: dict[str, str] = {"q": query}
        if int(page or 1) > 1:
            params["page"] = str(int(page))
        resp = self._session.get(
            _SM_SEARCH_URL,
            params=params,
            headers={
                "User-Agent": _SM_UA,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": _SM_HOME_URL,
            },
            timeout=self.timeout_seconds,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
        if status != 200:
            raise RuntimeError(f"Shenma returned HTTP {status}")
        return str(resp.text), str(getattr(resp, "url", "") or "")

    def _search_sync(self, query: str, count: int, page: int = 1) -> list[dict]:
        with self._lock:
            now = self._clock()
            if now < self._blocked_until:
                remaining = max(1, int(self._blocked_until - now))
                raise ShenmaCooldownError(f"Shenma anti-bot cooldown active ({remaining}s remaining)")

            last_exc: Exception | None = None
            for attempt in (0, 1):
                try:
                    if self._session is None:
                        self._session = self._session_factory()
                    html_text, final_url = self._fetch_once_locked(query, page)
                    if not _looks_like_shenma_captcha(html_text, final_url):
                        return parse_shenma_html(html_text, limit=count)
                    # First CAPTCHA: drop cookies/session and retry once.
                    self._close_session()
                    last_exc = ShenmaCooldownError("Shenma returned CAPTCHA verification page")
                except ShenmaCooldownError as exc:
                    last_exc = exc
                    self._close_session()
                except Exception as exc:
                    last_exc = exc
                    self._close_session()
                    break

            self._blocked_until = self._clock() + self.cooldown_seconds
            raise ShenmaCooldownError(
                f"Shenma unavailable ({str(last_exc or 'error')[:120]}); cooling down for {int(self.cooldown_seconds)}s"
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


def _scan_json_object(text: str, start: int) -> tuple[str | None, int]:
    """Return a balanced ``{...}`` slice starting at ``start`` (string-aware)."""
    if start < 0 or start >= len(text) or text[start] != "{":
        return None, start
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:idx + 1], idx + 1
    return None, start


def _iter_toutiao_data_blocks(html_text: str):
    """Yield parsed ``data`` JSON objects embedded in Toutiao flow scripts."""
    pos = 0
    marker_len = len(_TT_FLOW_MARKER)
    while True:
        idx = html_text.find(_TT_FLOW_MARKER, pos)
        if idx < 0:
            return
        brace = html_text.find("{", idx + marker_len)
        wrapper, end = _scan_json_object(html_text, brace)
        if wrapper is None:
            return
        match = re.match(r"^\{\s*data\s*:\s*", wrapper)
        data_start = wrapper.find("{", match.end() - 1) if match else -1
        if data_start >= 0:
            raw_data, _ = _scan_json_object(wrapper, data_start)
            if raw_data:
                try:
                    parsed = json.loads(raw_data)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    yield parsed
        pos = end


def _strip_html_tags(text: str) -> str:
    return _normalize_space(re.sub(r"<[^>]+>", "", text or ""))


def _toutiao_field_text(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("text") or value.get("marked") or ""
    return _strip_html_tags(str(value or ""))


def _decode_toutiao_url(url: str) -> str:
    """Unwrap Toutiao zlink/jump redirect URLs to the real article URL."""
    current = str(url or "").strip()
    for _ in range(3):
        parsed = urlparse(current)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        host = (parsed.hostname or "").lower()
        if "toutiao.com" not in host and "zlink" not in host:
            return current
        query = parse_qs(parsed.query)
        nxt = ""
        for key in ("h5_url", "url"):
            values = query.get(key)
            if values and values[0].startswith("http"):
                nxt = unquote(values[0])
                break
        if not nxt or nxt == current:
            return current
        current = nxt
    return current


def parse_toutiao_html(html_text: str, limit: int = 10) -> list[dict]:
    """Extract organic result cards from Toutiao search SSR flow blocks."""
    rows: list[dict] = []
    seen: set[str] = set()
    for data in _iter_toutiao_data_blocks(html_text or ""):
        display = data.get("display") if isinstance(data.get("display"), dict) else {}
        title = _toutiao_field_text(data.get("title") or display.get("title"))
        if not title:
            continue
        info = display.get("info") if isinstance(display.get("info"), dict) else {}
        url = ""
        for candidate in (data.get("article_url"), data.get("url"), data.get("open_url"), info.get("url")):
            decoded = _decode_toutiao_url(str(candidate or ""))
            if decoded:
                url = decoded
                break
        if not url or url in seen or len(url) > 4096:
            continue
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        if not is_safe_url(url):
            continue
        emphasized = display.get("emphasized") if isinstance(display.get("emphasized"), dict) else {}
        summary = ""
        for candidate in (
            data.get("summary"),
            data.get("abstract"),
            display.get("summary"),
            emphasized.get("summary"),
        ):
            if candidate:
                summary = _toutiao_field_text(candidate)
                if summary:
                    break
        if summary.startswith(title):
            summary = summary[len(title):].strip()
        seen.add(url)
        rows.append({
            "title": title[:500],
            "url": url,
            "content": summary[:600],
            "engines": [TOUTIAO_DIRECT_NAME],
        })
        if len(rows) >= max(1, min(int(limit or 10), 30)):
            break
    return rows


def _looks_like_toutiao_captcha(html_text: str, final_url: str = "") -> bool:
    if _TT_FLOW_MARKER in (html_text or ""):
        return False
    low_url = (final_url or "").lower()
    if "captcha" in low_url or "verify" in low_url:
        return True
    match = _TITLE_RE.search(html_text or "")
    title = (match.group(1).strip() if match else "")
    return any(marker in title.lower() if marker.isascii() else marker in title for marker in _TT_CAPTCHA_MARKERS)


class ToutiaoCooldownError(RuntimeError):
    """Toutiao is cooling down after anti-bot verification responses."""


class ToutiaoDirectClient:
    """Thread-safe, rate-limited Toutiao HTTP client with cooldown circuit breaker."""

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
            else _float_env("TOUTIAO_DIRECT_MIN_INTERVAL", 2.0, 1.0, 60.0)
        )
        self.cooldown_seconds = (
            cooldown_seconds if cooldown_seconds is not None
            else _float_env("TOUTIAO_DIRECT_COOLDOWN", 600.0, 30.0, 86400.0)
        )
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None
            else _float_env("TOUTIAO_DIRECT_TIMEOUT", 8.0, 2.0, 30.0)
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

    def _fetch_once_locked(self, query: str, page: int = 1) -> tuple[str, str]:
        self._throttle()
        params: dict[str, str] = {"keyword": query, "pd": "synthesis"}
        if int(page or 1) > 1:
            params["offset"] = str((int(page) - 1) * _TT_PAGE_SIZE)
        resp = self._session.get(
            _TT_SEARCH_URL,
            params=params,
            headers={
                "User-Agent": _TT_UA,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": _TT_HOME_URL,
            },
            timeout=self.timeout_seconds,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
        if status != 200:
            raise RuntimeError(f"Toutiao returned HTTP {status}")
        return str(resp.text), str(getattr(resp, "url", "") or "")

    def _search_sync(self, query: str, count: int, page: int = 1) -> list[dict]:
        with self._lock:
            now = self._clock()
            if now < self._blocked_until:
                remaining = max(1, int(self._blocked_until - now))
                raise ToutiaoCooldownError(f"Toutiao anti-bot cooldown active ({remaining}s remaining)")

            last_exc: Exception | None = None
            for attempt in (0, 1):
                try:
                    if self._session is None:
                        self._session = self._session_factory()
                    html_text, final_url = self._fetch_once_locked(query, page)
                    if not _looks_like_toutiao_captcha(html_text, final_url):
                        return parse_toutiao_html(html_text, limit=count)
                    # First CAPTCHA: drop cookies/session and retry once.
                    self._close_session()
                    last_exc = ToutiaoCooldownError("Toutiao returned CAPTCHA verification page")
                except ToutiaoCooldownError as exc:
                    last_exc = exc
                    self._close_session()
                except Exception as exc:
                    last_exc = exc
                    self._close_session()
                    break

            self._blocked_until = self._clock() + self.cooldown_seconds
            raise ToutiaoCooldownError(
                f"Toutiao unavailable ({str(last_exc or 'error')[:120]}); cooling down for {int(self.cooldown_seconds)}s"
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


_shenma_client: ShenmaDirectClient | None = None
_shenma_client_lock = threading.Lock()


def get_shenma_client() -> ShenmaDirectClient:
    global _shenma_client
    if _shenma_client is None:
        with _shenma_client_lock:
            if _shenma_client is None:
                _shenma_client = ShenmaDirectClient()
    return _shenma_client


_toutiao_client: ToutiaoDirectClient | None = None
_toutiao_client_lock = threading.Lock()


def get_toutiao_client() -> ToutiaoDirectClient:
    global _toutiao_client
    if _toutiao_client is None:
        with _toutiao_client_lock:
            if _toutiao_client is None:
                _toutiao_client = ToutiaoDirectClient()
    return _toutiao_client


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

    if normalized == SHENMA_DIRECT_NAME:
        try:
            rows = await get_shenma_client().search(query, limit, page=max(1, int(page or 1)))
            return CustomEngineResult(results=rows[:limit])
        except ShenmaCooldownError as exc:
            return CustomEngineResult(error=str(exc)[:200])
        except Exception as exc:
            return CustomEngineResult(error=f"Shenma request failed ({type(exc).__name__}): {str(exc)[:120]}")

    if normalized == TOUTIAO_DIRECT_NAME:
        try:
            rows = await get_toutiao_client().search(query, limit, page=max(1, int(page or 1)))
            return CustomEngineResult(results=rows[:limit])
        except ToutiaoCooldownError as exc:
            return CustomEngineResult(error=str(exc)[:200])
        except Exception as exc:
            return CustomEngineResult(error=f"Toutiao request failed ({type(exc).__name__}): {str(exc)[:120]}")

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
    if _shenma_client is not None:
        shenma = _shenma_client.status()
    else:
        shenma = {
            "cooldown_remaining_s": 0,
            "cooldown_seconds": int(_float_env("SHENMA_DIRECT_COOLDOWN", 600.0, 30.0, 86400.0)),
            "min_interval_s": _float_env("SHENMA_DIRECT_MIN_INTERVAL", 2.0, 1.0, 30.0),
            "timeout_s": _float_env("SHENMA_DIRECT_TIMEOUT", 8.0, 2.0, 30.0),
        }
    if _toutiao_client is not None:
        toutiao = _toutiao_client.status()
    else:
        toutiao = {
            "cooldown_remaining_s": 0,
            "cooldown_seconds": int(_float_env("TOUTIAO_DIRECT_COOLDOWN", 600.0, 30.0, 86400.0)),
            "min_interval_s": _float_env("TOUTIAO_DIRECT_MIN_INTERVAL", 2.0, 1.0, 30.0),
            "timeout_s": _float_env("TOUTIAO_DIRECT_TIMEOUT", 8.0, 2.0, 30.0),
        }
    return {"baidu-direct": baidu, "shenma-direct": shenma, "toutiao-direct": toutiao}
