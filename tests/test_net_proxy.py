from __future__ import annotations

import asyncio
import inspect

from app import net_proxy


def test_net_proxy_runs_egress_and_fetch_servers_together(monkeypatch) -> None:
    calls: list[str] = []

    async def fake_egress() -> None:
        calls.append("egress")

    async def fake_fetch() -> None:
        calls.append("fetch")

    monkeypatch.setattr(net_proxy.egress_proxy, "main", fake_egress)
    monkeypatch.setattr(net_proxy.fetch_proxy, "main", fake_fetch)
    assert inspect.iscoroutinefunction(net_proxy.main)
    asyncio.run(net_proxy.main())
    assert sorted(calls) == ["egress", "fetch"]
