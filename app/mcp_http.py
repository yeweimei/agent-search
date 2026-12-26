"""Remote Streamable-HTTP MCP endpoint (``/mcp``) for AgentSearch.

Hosts the same tool catalog as the stdio ``agent-search-mcp`` package so remote
MCP clients only need the server URL plus their AgentSearch bearer token. It is
mounted into the main FastAPI app; the existing Bearer-token auth middleware
protects ``/mcp`` (it is not in the unauthenticated path list).

The transport is *stateless* Streamable HTTP: each request is independent, no
session state is kept in the API process. The caller's Authorization token is
captured per HTTP request and reused for the loopback API calls made by the MCP
tool handlers, so every tool call is subject to the same token state and rate
limits as a direct API call.
"""

from __future__ import annotations

import contextvars
import logging
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.responses import JSONResponse

logger = logging.getLogger("agentsearch.mcp_http")

try:
    from agent_search_mcp.server import make_server
except ImportError:  # repo checkout: mcp-server/ lives next to app/
    _MCP_ROOT = Path(__file__).resolve().parent.parent / "mcp-server"
    if _MCP_ROOT.is_dir() and str(_MCP_ROOT) not in sys.path:
        sys.path.insert(0, str(_MCP_ROOT))
    from agent_search_mcp.server import make_server

DEFAULT_LOCAL_API_URL = "http://127.0.0.1:3939"

_request_token: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agentsearch_mcp_request_token", default=None
)


def _current_token() -> str | None:
    return _request_token.get()


def build_session_manager() -> StreamableHTTPSessionManager:
    local_api_url = os.getenv("MCP_LOCAL_API_URL", DEFAULT_LOCAL_API_URL).rstrip("/")
    server = make_server(local_api_url, token=None, token_provider=_current_token)
    return StreamableHTTPSessionManager(app=server, stateless=True)


class McpHttpApp:
    """ASGI app mounted at ``/mcp`` with token context and manager lifecycle."""

    def __init__(self) -> None:
        self._manager: StreamableHTTPSessionManager | None = None

    def start(self) -> StreamableHTTPSessionManager:
        self._manager = build_session_manager()
        logger.info("MCP HTTP endpoint ready at /mcp (stateless streamable-http)")
        return self._manager

    def stop(self) -> None:
        self._manager = None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            # Lifespan/websocket scopes are not handled here.
            return
        manager = self._manager
        if manager is None:
            response = JSONResponse({"detail": "MCP endpoint is not available"}, status_code=503)
            await response(scope, receive, send)
            return
        token = None
        for key, value in scope.get("headers") or []:
            if key.lower() == b"authorization":
                raw = value.decode("latin-1")
                if raw[:7].lower() == "bearer ":
                    token = raw[7:].strip()
                break
        reset = _request_token.set(token)
        try:
            await manager.handle_request(scope, receive, send)
        finally:
            _request_token.reset(reset)


mcp_http_app = McpHttpApp()
