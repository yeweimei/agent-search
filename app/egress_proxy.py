"""Dynamic outbound proxy for AgentSearch.

Three listener ports identify the traffic class so the admin panel can toggle
search engines, API/content fetching, and browser rendering independently:

* ``EGRESS_SEARCH_PORT``  (default 8889) -> channel ``search`` (SearXNG)
* ``EGRESS_API_PORT``     (default 8890) -> channel ``api`` (API / fetch-proxy)
* ``EGRESS_BROWSER_PORT`` (default 8891) -> channel ``browser`` (browser service)
* ``EGRESS_CRAWL_PORT``    (default 8893) -> channel ``crawl`` (Crawl4AI service)

The proxy validates public destinations itself, then either opens a direct
connection or tunnels through the configured HTTP upstream proxy.  It never
falls back to a direct connection when an enabled upstream proxy fails.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import socket
import time
from urllib.parse import urlsplit

from app.egress_config import (
    CHANNELS,
    EgressConfigError,
    load_egress_config,
    proxy_credentials,
    proxy_should_be_used,
    public_egress_config,
)

logger = logging.getLogger("agentsearch.egress_proxy")

LISTEN_HOST = os.getenv("EGRESS_LISTEN_HOST", "0.0.0.0").strip() or "0.0.0.0"
SEARCH_PORT = int(os.getenv("EGRESS_SEARCH_PORT", "8889"))
API_PORT = int(os.getenv("EGRESS_API_PORT", "8890"))
BROWSER_PORT = int(os.getenv("EGRESS_BROWSER_PORT", "8891"))
CRAWL_PORT = int(os.getenv("EGRESS_CRAWL_PORT", "8893"))
CONTROL_PORT = int(os.getenv("EGRESS_CONTROL_PORT", "8892"))
CONNECT_TIMEOUT = float(os.getenv("EGRESS_CONNECT_TIMEOUT", "15"))
MAX_HEADER_BYTES = int(os.getenv("EGRESS_MAX_HEADER_BYTES", "65536"))
MAX_CONCURRENT = max(1, int(os.getenv("EGRESS_MAX_CONCURRENT", "128")))
_capacity = asyncio.Semaphore(MAX_CONCURRENT)


class EgressBlockedError(OSError):
    """The destination or request is not allowed."""


class EgressUpstreamError(OSError):
    """The selected upstream proxy or target connection failed."""


def _split_host_port(value: str, default_port: int) -> tuple[str, int]:
    raw = value.strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            raise EgressBlockedError("Malformed IPv6 authority")
        host = raw[1:end]
        port = int(raw[end + 2 :]) if raw[end + 1 :].startswith(":") else default_port
    elif raw.count(":") == 1:
        host, port_text = raw.rsplit(":", 1)
        port = int(port_text)
    else:
        host, port = raw, default_port
    if not host or not (1 <= port <= 65535):
        raise EgressBlockedError("Invalid destination host or port")
    return host, port


def _validated_ip(address: str) -> str:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError as exc:
        raise EgressBlockedError(f"Invalid destination address: {address}") from exc
    if (
        not parsed.is_global
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
        or "%" in address
    ):
        raise EgressBlockedError(f"Non-global destination blocked: {parsed}")
    return parsed.compressed


def _resolve_public(host: str, port: int) -> list[str]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        try:
            rows = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except (socket.gaierror, OSError) as exc:
            raise EgressBlockedError(f"DNS resolution failed for {host}") from exc
        addresses: list[str] = []
        for row in rows:
            try:
                address = _validated_ip(row[4][0])
            except EgressBlockedError:
                # Resolvers can return synthetic/non-global answers (for
                # example a poisoned AAAA record) alongside a usable public
                # address. Only validated global addresses are ever dialed.
                continue
            if address not in addresses:
                addresses.append(address)
        if not addresses:
            raise EgressBlockedError(f"DNS returned no addresses for {host}")
        return addresses
    return [_validated_ip(literal.compressed)]


async def _open_tcp(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.wait_for(asyncio.open_connection(host, port), CONNECT_TIMEOUT)


def _upstream_details(config: dict) -> tuple[str, int, str]:
    parsed = urlsplit(str(config.get("proxy_url") or ""))
    if parsed.scheme != "http" or not parsed.hostname:
        raise EgressUpstreamError("Unsupported upstream proxy URL")
    port = parsed.port or 80
    username, password = proxy_credentials(config)
    auth = ""
    if username or password:
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        auth = f"Proxy-Authorization: Basic {token}\r\n"
    return parsed.hostname, port, auth


async def _open_via_http_proxy(
    target_host: str, port: int, config: dict
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    proxy_host, proxy_port, auth_header = _upstream_details(config)
    authority_host = f"[{target_host}]" if ":" in target_host else target_host
    authority = f"{authority_host}:{port}"
    try:
        reader, writer = await _open_tcp(proxy_host, proxy_port)
    except Exception as exc:
        raise EgressUpstreamError(f"Upstream proxy connection failed: {exc}") from exc

    try:
        request = (
            f"CONNECT {authority} HTTP/1.1\r\n"
            f"Host: {authority}\r\n"
            f"{auth_header}"
            "Proxy-Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
        writer.write(request)
        await writer.drain()
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)
    except Exception as exc:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        raise EgressUpstreamError(f"Upstream proxy handshake failed: {exc}") from exc

    lines = header.split(b"\r\n", 1)
    status_line = lines[0].decode("latin-1", "replace")
    status_parts = status_line.split(" ", 2)
    if len(status_parts) < 2 or status_parts[1] != "200":
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        raise EgressUpstreamError(f"Upstream proxy rejected CONNECT: {status_line[:160]}")
    return reader, writer


async def _open_target(
    host: str, port: int, config: dict, channel: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    addresses = _resolve_public(host, port)
    use_proxy = proxy_should_be_used(config, channel, host)

    if use_proxy:
        # Validation resolved a public address above. Forward the original
        # hostname to the trusted upstream proxy so domain-based routing rules
        # (e.g. Clash rules) and TLS SNI continue to work.
        return await _open_via_http_proxy(host, port, config)

    last_error = None
    for address in addresses:
        try:
            return await _open_tcp(address, port)
        except Exception as exc:
            last_error = exc
    assert last_error is not None
    raise EgressUpstreamError(f"Direct connection failed: {last_error}")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        if not writer.is_closing():
            writer.close()


async def _write_response(
    writer: asyncio.StreamWriter, status: int, reason: str, body: bytes = b""
) -> None:
    if not body:
        body = reason.encode("utf-8")
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\n".encode("ascii", "replace")
        + f"Content-Length: {len(body)}\r\nConnection: close\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n".encode("ascii")
        + body
    )
    await writer.drain()


async def _handle_proxy_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    channel: str,
) -> None:
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        header = await reader.readuntil(b"\r\n\r\n")
        if len(header) > MAX_HEADER_BYTES:
            raise EgressBlockedError("Proxy request headers too large")
        lines = header.split(b"\r\n")
        method, target, version = lines[0].decode("latin-1").split(" ", 2)

        if method.upper() == "GET" and target == "/live":
            await _write_response(writer, 200, "OK", b'{"status":"alive"}')
            return

        config = load_egress_config()
        connect_host: str
        connect_port: int
        if method.upper() == "CONNECT":
            connect_host, connect_port = _split_host_port(target, 443)
            upstream_reader, upstream_writer = await _open_target(
                connect_host, connect_port, config, channel
            )
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        else:
            parsed = urlsplit(target)
            if parsed.scheme != "http" or not parsed.hostname:
                raise EgressBlockedError("Forward proxy requires an absolute http:// URL")
            connect_host = parsed.hostname
            connect_port = parsed.port or 80
            upstream_reader, upstream_writer = await _open_target(
                connect_host, connect_port, config, channel
            )
            path = parsed.path or "/"
            if parsed.query:
                path += f"?{parsed.query}"
            lines[0] = f"{method} {path} {version}".encode("latin-1")
            filtered = [
                line
                for line in lines
                if not line.lower().startswith((b"proxy-authorization:", b"proxy-connection:"))
            ]
            upstream_writer.write(b"\r\n".join(filtered))
            await upstream_writer.drain()

        await asyncio.gather(
            _pipe(reader, upstream_writer),
            _pipe(upstream_reader, writer),
        )
    except EgressBlockedError as exc:
        logger.warning("Egress request blocked (%s): %s", channel, str(exc)[:200])
        if not writer.is_closing():
            await _write_response(writer, 403, "Blocked", str(exc).encode("utf-8"))
    except EgressConfigError as exc:
        logger.error("Egress configuration error (%s): %s", channel, exc)
        if not writer.is_closing():
            await _write_response(writer, 502, "Proxy Configuration Error", str(exc).encode("utf-8"))
    except EgressUpstreamError as exc:
        logger.warning("Egress upstream failure (%s): %s", channel, str(exc)[:200])
        if not writer.is_closing():
            await _write_response(writer, 502, "Proxy Error", str(exc).encode("utf-8"))
    except (ValueError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        logger.warning("Egress request failed (%s): %s", channel, str(exc)[:200])
        if not writer.is_closing():
            await _write_response(writer, 502, "Proxy Error", str(exc).encode("utf-8"))
    finally:
        if upstream_writer is not None and not upstream_writer.is_closing():
            upstream_writer.close()
        if not writer.is_closing():
            writer.close()


async def handle_proxy_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    channel: str,
) -> None:
    acquired = False
    try:
        await asyncio.wait_for(_capacity.acquire(), timeout=0.1)
        acquired = True
        await _handle_proxy_client(reader, writer, channel)
    except asyncio.TimeoutError:
        if not writer.is_closing():
            await _write_response(writer, 503, "At Capacity", b"Egress proxy is at capacity")
    finally:
        if acquired:
            _capacity.release()


async def _read_json_body(reader: asyncio.StreamReader, headers: dict[str, str]) -> dict:
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        length = 0
    if length < 0 or length > 32768:
        raise EgressBlockedError("Invalid request body size")
    raw = await reader.readexactly(length) if length else b"{}"
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise EgressBlockedError("JSON body must be an object")
    return data


async def _handle_control_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        header = await reader.readuntil(b"\r\n\r\n")
        lines = header.split(b"\r\n")
        method, target, _ = lines[0].decode("latin-1").split(" ", 2)
        headers: dict[str, str] = {}
        for raw_line in lines[1:]:
            if b":" in raw_line:
                key, value = raw_line.split(b":", 1)
                headers[key.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()

        if method.upper() == "GET" and target.split("?", 1)[0] == "/live":
            try:
                cfg = public_egress_config(load_egress_config())
                payload = {"status": "alive", "config": cfg}
                await _write_response(
                    writer, 200, "OK", json.dumps(payload, ensure_ascii=False).encode("utf-8")
                )
            except Exception as exc:
                payload = {"status": "degraded", "error": str(exc)[:300]}
                await _write_response(
                    writer, 503, "Unavailable", json.dumps(payload, ensure_ascii=False).encode("utf-8")
                )
            return

        if method.upper() == "POST" and target.split("?", 1)[0] == "/test":
            body = await _read_json_body(reader, headers)
            channel = str(body.get("channel") or "").strip().lower()
            if channel not in CHANNELS:
                raise EgressBlockedError(f"channel must be one of {', '.join(CHANNELS)}")
            test_url = str(body.get("url") or "https://www.google.com")
            parsed = urlsplit(test_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise EgressBlockedError("Invalid test URL")
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            started = time.monotonic()
            cfg = load_egress_config()
            upstream_reader, upstream_writer = await _open_target(
                parsed.hostname, port, cfg, channel
            )
            upstream_writer.close()
            try:
                await upstream_writer.wait_closed()
            except Exception:
                pass
            payload = {
                "ok": True,
                "channel": channel,
                "url": test_url,
                "proxy_used": proxy_should_be_used(cfg, channel, parsed.hostname),
                "latency_ms": round((time.monotonic() - started) * 1000, 1),
            }
            await _write_response(
                writer, 200, "OK", json.dumps(payload, ensure_ascii=False).encode("utf-8")
            )
            return

        await _write_response(writer, 404, "Not Found", b"not found")
    except EgressConfigError as exc:
        await _write_response(
            writer, 502, "Proxy Configuration Error", str(exc).encode("utf-8")
        )
    except EgressBlockedError as exc:
        await _write_response(writer, 400, "Bad Request", str(exc).encode("utf-8"))
    except EgressUpstreamError as exc:
        await _write_response(writer, 502, "Proxy Error", str(exc).encode("utf-8"))
    except (ValueError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        await _write_response(writer, 400, "Bad Request", str(exc).encode("utf-8"))
    finally:
        if not writer.is_closing():
            writer.close()


async def main() -> None:
    listeners = [
        ("search", SEARCH_PORT),
        ("api", API_PORT),
        ("browser", BROWSER_PORT),
        ("crawl", CRAWL_PORT),
    ]
    servers = []
    for channel, port in listeners:
        if port <= 0:
            continue
        server = await asyncio.start_server(
            lambda r, w, ch=channel: handle_proxy_client(r, w, ch),
            LISTEN_HOST,
            port,
            limit=MAX_HEADER_BYTES + 1,
        )
        servers.append(server)
        logger.info("Egress proxy %s channel listening on %s:%s", channel, LISTEN_HOST, port)

    control_server = await asyncio.start_server(
        _handle_control_client, LISTEN_HOST, CONTROL_PORT, limit=MAX_HEADER_BYTES + 1
    )
    servers.append(control_server)
    logger.info("Egress control listening on %s:%s", LISTEN_HOST, CONTROL_PORT)

    try:
        await asyncio.gather(*(server.serve_forever() for server in servers))
    finally:
        for server in servers:
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(main())
