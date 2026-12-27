#!/usr/bin/env python3
"""AgentSearch MCP Tool Server — wraps localhost:3939 as MCP tools."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

BASE_URL = "http://localhost:3939"


def load_token() -> str | None:
    """Load AgentSearch bearer token from env or common local credential files."""
    env_token = os.getenv("AGENT_SEARCH_TOKEN") or os.getenv("AGENTSEARCH_TOKEN")
    if env_token:
        return env_token.strip()

    candidates = [
        Path.home() / ".openclaw" / "workspace" / "credentials" / "agent-search-token.txt",
        Path.home() / ".config" / "agent-search" / "token",
    ]
    for path in candidates:
        try:
            if path.exists():
                token = path.read_text(encoding="utf-8").strip()
                if token:
                    return token
        except OSError:
            continue
    return None


def validate_transport(base_url: str, token: str | None, *, allow_insecure_http: bool = False) -> str:
    """Reject remote plaintext bearer-token transport unless explicitly opted in."""
    normalized = base_url.rstrip("/")
    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("base_url must be an absolute HTTP(S) URL")
    if not token or parsed.scheme == "https" or allow_insecure_http:
        return normalized
    hostname = parsed.hostname.lower().rstrip(".")
    loopback = hostname == "localhost" or hostname.endswith(".localhost")
    if not loopback:
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = False
    if not loopback:
        raise ValueError(
            "Refusing to send a bearer token over non-loopback plaintext HTTP; "
            "use HTTPS or pass --allow-insecure-http explicitly"
        )
    return normalized


def _build_search_params(arguments: dict | None, default_count: int = 10) -> dict:
    """Build /search query params; explicit engines take precedence over mode."""
    args = arguments or {}
    params: dict = {"q": args["query"], "count": args.get("count", default_count)}
    for name in ("engines", "domain", "exclude_domains"):
        if args.get(name):
            params[name] = args[name]
    if args.get("mode") and not params.get("engines"):
        params["mode"] = args["mode"]
    if args.get("fetch"):
        params["fetch"] = "true"
    for k in ("time_range", "language"):
        if args.get(k):
            params[k] = args[k]
    if args.get("page"):
        params["page"] = args["page"]
    if args.get("rerank") is True:
        params["rerank"] = "true"
    elif args.get("rerank") is False:
        params["rerank"] = "false"
    return params


def make_server(
    base_url: str,
    token: str | None = None,
    *,
    allow_insecure_http: bool = False,
    token_provider: Callable[[], str | None] | None = None,
) -> Server:
    """Build the AgentSearch MCP server.

    ``token_provider`` is optional and used by the hosted HTTP endpoint: when
    given, its return value overrides the static bearer token for each tool
    call (the remote endpoint forwards the caller's own token).
    """
    base_url = validate_transport(base_url, token, allow_insecure_http=allow_insecure_http)
    timeout = httpx.Timeout(120, connect=10)
    static_headers = {"Authorization": f"Bearer {token}"} if token else None

    def _add_optional(params: dict, arguments: dict, *names: str) -> dict:
        for name in names:
            value = arguments.get(name)
            if value is not None and value != "":
                params[name] = value
        return params

    async def _list_tools() -> list[Tool]:
        return [
            Tool(
                name="health",
                description="Check AgentSearch and bounded SearXNG readiness without issuing a search.",
                inputSchema={"type": "object", "properties": {}},
            ),
            Tool(
                name="engines",
                description="List engines configured in the connected SearXNG instance.",
                inputSchema={"type": "object", "properties": {}},
            ),
            Tool(
                name="providers_stats",
                description="Return rolling provider and SearXNG attempt telemetry from AgentSearch.",
                inputSchema={"type": "object", "properties": {}},
            ),
            Tool(
                name="providers_health",
                description="Summarize provider health from recorded live AgentSearch attempts.",
                inputSchema={"type": "object", "properties": {}},
            ),
            Tool(
                name="search",
                description="SearXNG-backed web search with optional engine, strategy mode, domain, exclusion, and fetch controls.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"},
                        "count": {"type": "integer", "description": "Number of results (default 10)", "default": 10},
                        "engines": {"type": "string", "description": "Comma-separated engine names (e.g. bing,baidu-direct,quark). Takes precedence over mode."},
                        "mode": {"type": "string", "description": "Named strategy: general, browser, code, academic, news, private, reference, or community. Omit when specifying engines."},
                        "domain": {"type": "string", "description": "Restrict results to this domain"},
                        "exclude_domains": {"type": "string", "description": "Comma-separated domains to exclude"},
                        "fetch": {"type": "boolean", "description": "Also extract page content from top results", "default": False},
                        "rerank": {"type": "boolean", "description": "Use the server's local reranker model on an expanded candidate pool (omit to use server default)"},
                        "time_range": {"type": "string", "enum": ["day", "week", "month", "year"], "description": "Optional time filter day/week/month/year. Applies on engines supporting it (Bing web does not support it; auto pools auto-include yandex for time_range)"},
                        "page": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1, "description": "1-based result page (default 1)"},
                        "language": {"type": "string", "description": "Optional SearXNG language hint (e.g. zh-CN, en-US). Omit to let SearXNG auto-detect and allow mixed-language results."},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="search_strategy",
                description="Search with a named engine strategy. Modes: general, browser, code, academic, news, private, reference, community.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"},
                        "mode": {"type": "string", "description": "Named strategy (default general)", "default": "general"},
                        "count": {"type": "integer", "description": "Number of results (default 10)", "default": 10},
                        "domain": {"type": "string", "description": "Restrict results to this domain"},
                        "exclude_domains": {"type": "string", "description": "Comma-separated domains to exclude"},
                        "fetch": {"type": "boolean", "description": "Also extract page content from top results", "default": False},
                        "rerank": {"type": "boolean", "description": "Use the server's local reranker model on an expanded candidate pool (omit to use server default)"},
                        "time_range": {"type": "string", "enum": ["day", "week", "month", "year"], "description": "Optional time filter day/week/month/year. Applies on engines supporting it (Bing web does not support it; auto pools auto-include yandex for time_range)"},
                        "page": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1, "description": "1-based result page (default 1)"},
                        "language": {"type": "string", "description": "Optional SearXNG language hint (e.g. zh-CN, en-US). Omit to let SearXNG auto-detect and allow mixed-language results."},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="search_extract",
                description="Search and extract readable page content from top results.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"},
                        "count": {"type": "integer", "description": "Number of results (default 5)", "default": 5},
                        "engines": {"type": "string", "description": "Comma-separated engine names"},
                        "mode": {"type": "string", "description": "Named strategy: general, browser, code, academic, news, private, reference, or community"},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="deep_search",
                description="Multi-query fusion search. Generates 3-5 query variations and merges results for broader coverage.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"},
                        "count": {"type": "integer", "description": "Number of results (default 10)", "default": 10},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="policy_search",
                description="Policy/geopolitical search with source-library boost, junk filtering, and domain-quality ranking.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Policy/geopolitical search query"},
                        "count": {"type": "integer", "description": "Number of results (default 10)", "default": 10},
                        "fetch": {"type": "boolean", "description": "Extract page content", "default": False},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="source_search",
                description="Trace primary sources across curated government, research, and policy institutions.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Topic to trace"},
                        "count": {"type": "integer", "description": "Maximum results (default 15)", "default": 15},
                        "fetch": {"type": "boolean", "description": "Extract source page content", "default": False},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="source_institutions",
                description="List curated source registry institutions, optionally filtered by topic tag.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string", "description": "Optional topic tag filter"},
                    },
                },
            ),
            Tool(
                name="read_url",
                description="Extract readable content from any URL. By default uses the fast kill chain and falls back to Crawl4AI (browser rendering + clean Markdown) when extraction fails or returns too little text. Pass engine='crawl4ai' to force Crawl4AI, or engine='fast' to disable fallback.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "URL to extract content from. Some sites (e.g. baike.baidu.com, login/paywall or WAF-protected pages) may reject automated access; if extraction fails, skip or pick another source URL instead of retrying the same URL."},
                        "max_chars": {"type": "integer", "description": "Maximum content length"},
                        "skip_cache": {"type": "boolean", "description": "Bypass content cache", "default": False},
                        "engine": {"type": "string", "enum": ["auto", "fast", "crawl4ai"], "description": "Extraction backend: auto (default, kill-chain + Crawl4AI fallback), fast (kill-chain only), or crawl4ai (force Crawl4AI)", "default": "auto"},
                    },
                    "required": ["url"],
                },
            ),
            Tool(
                name="browser_fetch",
                description="Render a safe URL in an ephemeral browser context and extract readable text/links. Reports challenges instead of bypassing them.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "URL to render and extract"},
                        "max_chars": {"type": "integer", "description": "Maximum extracted content length"},
                        "max_links": {"type": "integer", "description": "Maximum rendered links to return"},
                        "timeout_ms": {"type": "integer", "description": "Browser render timeout in milliseconds"},
                    },
                    "required": ["url"],
                },
            ),
            Tool(
                name="read_batch",
                description="Batch extract content from multiple URLs concurrently (max 20). Supports auto/fallback to Crawl4AI, fast-only, or forcing Crawl4AI via engine.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "urls": {"type": "array", "items": {"type": "string"}, "description": "List of URLs to extract (max 20)"},
                        "max_chars": {"type": "integer", "description": "Maximum chars per result"},
                        "engine": {"type": "string", "enum": ["auto", "fast", "crawl4ai"], "description": "Extraction backend: auto (default, kill-chain + Crawl4AI fallback), fast (kill-chain only), or crawl4ai (force Crawl4AI)", "default": "auto"},
                    },
                    "required": ["urls"],
                },
            ),
            Tool(
                name="crawl_site",
                description="Depth-limited crawl of a website starting from a public URL using Crawl4AI (BFS/DFS). Crawls up to max_pages pages within max_depth hops and returns clean Markdown per page, plus optional structured data extracted via a JsonCssExtractionStrategy schema.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Starting public http(s) URL"},
                        "max_depth": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1, "description": "Maximum link hops from the start URL (0-3, default 1)"},
                        "max_pages": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10, "description": "Maximum pages to crawl (1-30, default 10)"},
                        "max_chars": {"type": "integer", "default": 4000, "description": "Maximum Markdown characters per page (default 4000)"},
                        "include_external": {"type": "boolean", "default": False, "description": "Allow following links to external domains (default false)"},
                        "css_selector": {"type": "string", "description": "Optional CSS selector restricting content extraction on each page"},
                        "extraction_schema": {"type": "object", "description": "Optional structured extraction spec: {type?: 'JsonCssExtractionStrategy'|'JsonXPathExtractionStrategy', schema: {name, baseSelector, fields: [{name, selector, type: 'text'|'attribute', attribute?}]}}. IMPORTANT: fields are extracted from DESCENDANTS of baseSelector, so baseSelector must be a container (e.g. 'body', 'div', 'article') and field selector must be a NON-EMPTY child selector (e.g. 'h2', 'a' or '.title'). Empty selector or selector equal to baseSelector returns []. Example: {schema: {name: 'Links', baseSelector: 'body', fields: [{name: 'text', selector: 'a', type: 'text'}]}}"},
                        "strategy": {"type": "string", "enum": ["bfs", "dfs"], "default": "bfs", "description": "Traversal strategy (bfs default)"},
                        "page_timeout_ms": {"type": "integer", "default": 15000, "description": "Per-page browser timeout in ms (default 15000)"},
                    },
                    "required": ["url"],
                },
            ),
            Tool(
                name="proxy_status",
                description="Read-only status of the server's outbound proxy configuration (enabled flag, channels, target hosts without credentials) and optional Crawl4AI / reranker availability. Useful for diagnosing slow or blocked fetches.",
                inputSchema={
                    "type": "object",
                    "properties": {},
                },
            ),
            Tool(
                name="news",
                description="Structured news search using the news engines enabled in the connected SearXNG instance.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "News topic to search"},
                        "count": {"type": "integer", "description": "Number of results (default 10)", "default": 10},
                        "engines": {"type": "string", "description": "Override comma-separated news engines"},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="search_jobs",
                description="Search job boards for job listings.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Job search query"},
                        "location": {"type": "string", "description": "Job location"},
                        "salary_min": {"type": "integer", "description": "Minimum salary filter"},
                    },
                    "required": ["query"],
                },
            ),
        ]

    async def _call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> list[TextContent] | CallToolResult:
        arguments = arguments or {}
        def _error(message: str) -> CallToolResult:
            return CallToolResult(
                content=[TextContent(type="text", text=message)],
                isError=True,
            )

        try:
            headers = static_headers
            if token_provider is not None:
                try:
                    dynamic_token = token_provider()
                except Exception:
                    dynamic_token = None
                if dynamic_token:
                    headers = {"Authorization": f"Bearer {dynamic_token}"}
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout, headers=headers) as client:
                if name == "health":
                    r = await client.get("/health")

                elif name == "engines":
                    r = await client.get("/engines")

                elif name == "providers_stats":
                    r = await client.get("/providers/stats")

                elif name == "providers_health":
                    r = await client.get("/providers/health")

                elif name == "search":
                    params = _build_search_params(arguments)
                    r = await client.get("/search", params=params)

                elif name == "search_strategy":
                    params = {
                        "q": arguments["query"],
                        "mode": arguments.get("mode", "general"),
                        "count": arguments.get("count", 10),
                    }
                    _add_optional(params, arguments, "domain", "exclude_domains", "time_range", "page", "language")
                    if arguments.get("fetch"):
                        params["fetch"] = "true"
                    if arguments.get("rerank") is True:
                        params["rerank"] = "true"
                    elif arguments.get("rerank") is False:
                        params["rerank"] = "false"
                    r = await client.get("/search/strategy", params=params)

                elif name == "search_extract":
                    params = _build_search_params(arguments, default_count=5)
                    r = await client.get("/search/extract", params=params)

                elif name == "deep_search":
                    r = await client.get("/search/deep", params={"q": arguments["query"], "count": arguments.get("count", 10)})

                elif name == "policy_search":
                    params = {"q": arguments["query"], "count": arguments.get("count", 10)}
                    if arguments.get("fetch"):
                        params["fetch"] = "true"
                    r = await client.get("/search/policy", params=params)

                elif name == "source_search":
                    params = {"q": arguments["query"], "count": arguments.get("count", 15)}
                    if arguments.get("fetch"):
                        params["fetch"] = "true"
                    r = await client.get("/search/sources", params=params)

                elif name == "source_institutions":
                    params = {}
                    _add_optional(params, arguments, "topic")
                    r = await client.get("/search/sources/institutions", params=params or None)

                elif name == "read_url":
                    params = {"url": arguments["url"]}
                    _add_optional(params, arguments, "max_chars", "engine")
                    if arguments.get("skip_cache"):
                        params["skip_cache"] = "true"
                    r = await client.get("/read", params=params)

                elif name == "browser_fetch":
                    params = {"url": arguments["url"]}
                    _add_optional(params, arguments, "max_chars", "max_links", "timeout_ms")
                    r = await client.get("/providers/browser/fetch", params=params)

                elif name == "read_batch":
                    body = {"urls": arguments["urls"]}
                    _add_optional(body, arguments, "max_chars", "engine")
                    r = await client.post("/read/batch", json=body)

                elif name == "crawl_site":
                    body = {"url": arguments["url"]}
                    _add_optional(
                        body,
                        arguments,
                        "max_depth", "max_pages", "max_chars", "include_external",
                        "css_selector", "extraction_schema", "strategy", "page_timeout_ms",
                    )
                    r = await client.post("/crawl/site", json=body)

                elif name == "proxy_status":
                    r = await client.get("/proxy/status")

                elif name == "news":
                    params = {"q": arguments["query"], "count": arguments.get("count", 10)}
                    _add_optional(params, arguments, "engines")
                    r = await client.get("/news", params=params)

                elif name == "search_jobs":
                    params = {"q": arguments["query"]}
                    _add_optional(params, arguments, "location", "salary_min")
                    r = await client.get("/search/jobs", params=params)

                else:
                    return _error(f"Unknown tool: {name}")

                r.raise_for_status()
                return [TextContent(type="text", text=json.dumps(r.json(), indent=2))]

        except httpx.ConnectError:
            return _error(f"Cannot connect to AgentSearch at {base_url}. Is it running?")
        except httpx.TimeoutException:
            return _error("Request to AgentSearch timed out.")
        except httpx.HTTPStatusError as e:
            return _error(f"AgentSearch returned HTTP {e.response.status_code}: {e.response.text[:500]}")
        except Exception as e:
            return _error(f"{type(e).__name__}: {e}")

    if hasattr(Server, "list_tools"):
        # MCP 1.x uses decorator-based handler registration.
        server = Server("agent-search")
        server.list_tools()(_list_tools)
        server.call_tool()(_call_tool)
        return server

    # MCP 2.x requires typed constructor callbacks. Preserve the error flag
    # from the security baseline instead of wrapping errors as successful text.
    from mcp.types import CallToolRequestParams, ListToolsResult

    async def _list_tools_v2(_context: Any, _params: Any) -> ListToolsResult:
        return ListToolsResult(tools=await _list_tools())

    async def _call_tool_v2(
        _context: Any, params: CallToolRequestParams
    ) -> CallToolResult:
        result = await _call_tool(params.name, params.arguments)
        return result if isinstance(result, CallToolResult) else CallToolResult(content=result)

    return Server(
        "agent-search",
        on_list_tools=_list_tools_v2,
        on_call_tool=_call_tool_v2,
    )


async def main(
    base_url: str,
    token: str | None = None,
    *,
    allow_insecure_http: bool = False,
):
    server = make_server(
        base_url,
        token=token or load_token(),
        allow_insecure_http=allow_insecure_http,
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def cli() -> None:
    import asyncio
    parser = argparse.ArgumentParser(description="AgentSearch MCP Server")
    parser.add_argument("--port", type=int, default=3939, help="AgentSearch port (default: 3939)")
    parser.add_argument("--host", default="localhost", help="AgentSearch host (default: localhost)")
    parser.add_argument("--base-url", default=None, help="Complete AgentSearch HTTP(S) base URL")
    parser.add_argument("--token", default=None, help="AgentSearch bearer token (default: env or user credential file)")
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="Explicitly permit a bearer token over remote plaintext HTTP",
    )
    args = parser.parse_args()
    base_url = args.base_url or f"http://{args.host}:{args.port}"
    asyncio.run(
        main(
            base_url,
            token=args.token,
            allow_insecure_http=args.allow_insecure_http,
        )
    )


if __name__ == "__main__":
    cli()
