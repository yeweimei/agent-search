"""Combined network proxy process.

Runs the URL-validating fetch proxy (ports 8888 API / 8887 browser) and the
dynamic egress proxy (ports 8889 search / 8890 api / 8891 browser / 8892
control) in one container so the validating layer forwards to egress over
loopback (127.0.0.1) instead of a separate container.
"""

from __future__ import annotations

import asyncio
import logging
import os

from app import egress_proxy, fetch_proxy

logger = logging.getLogger("agentsearch.net_proxy")


async def main() -> None:
    logger.info(
        "Starting combined proxy: fetch %s/%s + egress search/%s api/%s browser/%s crawl/%s control/%s",
        fetch_proxy.LISTEN_PORT,
        fetch_proxy.BROWSER_LISTEN_PORT,
        egress_proxy.SEARCH_PORT,
        egress_proxy.API_PORT,
        egress_proxy.BROWSER_PORT,
        egress_proxy.CRAWL_PORT,
        egress_proxy.CONTROL_PORT,
    )
    await asyncio.gather(egress_proxy.main(), fetch_proxy.main())


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(main())
