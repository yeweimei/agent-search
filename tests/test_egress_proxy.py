from __future__ import annotations

import asyncio
import json
import time

import pytest

from app import egress_proxy, fetch_proxy
from app.egress_config import (
    DEFAULT_CONFIG,
    EgressConfigError,
    load_egress_config,
    normalize_egress_config,
    proxy_should_be_used,
    public_egress_config,
    write_egress_config,
)


def _base_config(**overrides):
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(
        {
            "enabled": True,
            "proxy_url": "http://127.0.0.1:7897",
            "channels": {"search": True, "api": True, "browser": True},
        }
    )
    cfg.update(overrides)
    return cfg


def test_egress_config_validation_and_password_redaction(tmp_path) -> None:
    cfg = normalize_egress_config(_base_config(password="s3cret"), None)
    write_egress_config(cfg, tmp_path / "egress.json")
    loaded = load_egress_config(tmp_path / "egress.json")
    assert loaded["password"] == "s3cret"
    public = public_egress_config(loaded)
    assert "password" not in public
    assert public["password_set"] is True

    with pytest.raises(EgressConfigError):
        normalize_egress_config({"enabled": True, "proxy_url": "socks5://127.0.0.1:1080"})
    with pytest.raises(EgressConfigError):
        normalize_egress_config({"enabled": True, "proxy_url": ""})
    with pytest.raises(EgressConfigError):
        normalize_egress_config({"enabled": True, "proxy_url": "http://127.0.0.1:7897", "channels": {"search": "maybe"}})


def test_proxy_channel_selection_and_no_proxy(tmp_path) -> None:
    cfg = _base_config(no_proxy="localhost,.internal.example")
    assert proxy_should_be_used(cfg, "search", "example.com") is True
    assert proxy_should_be_used(cfg, "search", "api.internal.example") is False
    assert proxy_should_be_used(cfg, "api", "example.com") is True
    assert proxy_should_be_used(_base_config(enabled=False), "search", "example.com") is False
    assert proxy_should_be_used(_base_config(channels={"search": False, "api": True, "browser": True}), "search", "example.com") is False


def test_egress_blocks_non_global_destinations() -> None:
    with pytest.raises(egress_proxy.EgressBlockedError):
        egress_proxy._resolve_public("127.0.0.1", 80)
    with pytest.raises(egress_proxy.EgressBlockedError):
        egress_proxy._resolve_public("10.0.0.1", 443)


def test_egress_resolver_ignores_non_global_answer_when_public_answer_exists(monkeypatch) -> None:
    rows = [
        (10, 1, 6, "", ("2001::1", 443, 0, 0)),
        (2, 1, 6, "", ("93.184.216.34", 443)),
    ]
    monkeypatch.setattr(egress_proxy.socket, "getaddrinfo", lambda *args, **kwargs: rows)
    assert egress_proxy._resolve_public("example.com", 443) == ["93.184.216.34"]


def test_egress_upstream_connect_uses_validated_ip_and_no_direct_fallback(monkeypatch, tmp_path) -> None:
    cfg_path = tmp_path / "egress.json"
    write_egress_config(_base_config(), cfg_path)
    monkeypatch.setenv("EGRESS_CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(egress_proxy, "_resolve_public", lambda host, port: ["93.184.216.34"])

    requests: list[str] = []

    async def scenario() -> None:
        async def upstream_handler(reader, writer):
            header = await reader.readuntil(b"\r\n\r\n")
            requests.append(header.decode("latin-1"))
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.close()

        server = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        cfg = _base_config(proxy_url=f"http://127.0.0.1:{port}")
        try:
            reader, writer = await egress_proxy._open_target("example.com", 443, cfg, "search")
            assert reader is not None
            writer.close()
            await writer.wait_closed()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())
    assert requests and requests[0].startswith("CONNECT example.com:443 HTTP/1.1")

    # If the enabled upstream fails, the proxy must not fall back to direct.
    calls: list[tuple[str, int]] = []

    async def failing_proxy(*args, **kwargs):
        raise egress_proxy.EgressUpstreamError("proxy down")

    async def open_tcp_recorder(host, port):
        calls.append((host, port))
        raise AssertionError("direct fallback attempted")

    monkeypatch.setattr(egress_proxy, "_open_via_http_proxy", failing_proxy)
    monkeypatch.setattr(egress_proxy, "_open_tcp", open_tcp_recorder)
    with pytest.raises(egress_proxy.EgressUpstreamError):
        asyncio.run(egress_proxy._open_target("example.com", 443, _base_config(), "search"))
    assert calls == []


def test_fetch_proxy_can_forward_validated_ip_to_egress_tunnel(monkeypatch) -> None:
    seen: list[str] = []

    async def scenario() -> None:
        async def egress_handler(reader, writer):
            header = await reader.readuntil(b"\r\n\r\n")
            seen.append(header.decode("latin-1"))
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(0.1)
            writer.close()

        server = await asyncio.start_server(egress_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(fetch_proxy, "EGRESS_PROXY_HOST", "127.0.0.1")
        try:
            reader, writer = await fetch_proxy._open_egress_tunnel("93.184.216.34", 443, port)
            writer.close()
            await writer.wait_closed()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())
    assert seen and seen[0].startswith("CONNECT 93.184.216.34:443 HTTP/1.1")
