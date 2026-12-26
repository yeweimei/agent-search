from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from app import main
from tests.test_api import FakeSearxngClient


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
def live_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_DB_PATH", str(data_dir / "admin.db"))
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(data_dir / "egress.json"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "correct horse battery staple")
    monkeypatch.setenv("ADMIN_SESSION_TTL_SECONDS", "3600")
    monkeypatch.setattr(main, "_AUTH_TOKEN", "mcp-test-token")
    monkeypatch.setattr(main, "http_client", FakeSearxngClient())
    monkeypatch.setattr(main, "content_cache", None)
    port = _free_port()
    monkeypatch.setenv("MCP_LOCAL_API_URL", f"http://127.0.0.1:{port}")

    server = uvicorn.Server(
        uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(150):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "API server did not start for MCP HTTP test"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


INIT_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0.1"},
    },
}
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def test_mcp_endpoint_requires_bearer_token(live_mcp) -> None:
    base = live_mcp
    unauth = httpx.post(base + "/mcp", json=INIT_BODY, headers=MCP_HEADERS, timeout=10)
    assert unauth.status_code == 401
    wrong = httpx.post(
        base + "/mcp",
        json=INIT_BODY,
        headers={**MCP_HEADERS, "Authorization": "Bearer wrong-token"},
        timeout=10,
    )
    assert wrong.status_code == 401
    # Both /mcp and /mcp/ answer directly (no 307 redirect that POST clients drop).
    for path in ("/mcp", "/mcp/"):
        ok = httpx.post(
            base + path,
            json=INIT_BODY,
            headers={**MCP_HEADERS, "Authorization": "Bearer mcp-test-token"},
            timeout=10,
        )
        assert ok.status_code == 200, (path, ok.status_code, ok.text[:200])


async def _mcp_session_checks(base: str, token: str) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as hc:
        async with streamable_http_client(base + "/mcp", http_client=hc) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init = await session.initialize()
                assert init.server_info.name == "agent-search"
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert {"search", "read_url", "health", "engines"} <= names
                health = await session.call_tool("health", {})
                assert not health.is_error
                assert "degraded" in health.content[0].text or "healthy" in health.content[0].text
                engines = await session.call_tool("engines", {})
                assert not engines.is_error, engines.content[0].text[:300]
                assert "duckduckgo" in engines.content[0].text


def test_mcp_http_initialize_list_and_call_tools(live_mcp) -> None:
    asyncio.run(_mcp_session_checks(live_mcp, "mcp-test-token"))


def test_mcp_http_forwards_the_callers_store_token_to_loopback(live_mcp) -> None:
    """A store-issued token works through /mcp end to end.

    The hosted MCP server must call the local API with the *caller's* token
    (the server is built with token=None); otherwise the loopback engines call
    would be 401 and the tool would return isError.
    """
    base = live_mcp
    with httpx.Client(base_url=base, timeout=10) as client:
        login = client.post(
            "/web/api/auth/login",
            json={"username": "admin", "password": "correct horse battery staple"},
        )
        assert login.status_code == 200, login.text
        csrf = login.json()["csrf_token"]
        created = client.post(
            "/web/api/tokens",
            json={"name": "mcp-caller"},
            headers={"X-CSRF-Token": csrf},
        )
        assert created.status_code == 200, created.text
        new_token = created.json()["token"]

    bad = httpx.post(
        base + "/mcp",
        json=INIT_BODY,
        headers={**MCP_HEADERS, "Authorization": "Bearer not-a-real-token"},
        timeout=10,
    )
    assert bad.status_code == 401
    asyncio.run(_mcp_session_checks(base, new_token))
