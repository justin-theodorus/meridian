"""Breaking connections with Toxiproxy, over its HTTP API.

Its proxies are listed in `deploy/chaos/`. None may be between the gateway and the Simulator
(ADR 0021).
"""

import logging
from typing import Literal, Self

import httpx

type Direction = Literal["upstream", "downstream"]
"""Requests travel upstream and answers downstream."""

BOTS_PROXY = "gateway"
"""The proxy that Bots reach the gateway through."""
_TIMEOUT_SECONDS = 15
# Added both to what goes out and to what comes back, on every connection at once.
_LATENCY_MS = 50
_JITTER_MS = 25

logger = logging.getLogger(__name__)


class Toxiproxy:
    def __init__(self, url: str) -> None:
        self._http = httpx.AsyncClient(base_url=url, timeout=_TIMEOUT_SECONDS, trust_env=False)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def proxies(self) -> list[str]:
        """Every connection that can be broken, by name."""
        return sorted((await self._http.get("/proxies")).raise_for_status().json())

    async def lose(self, proxy: str, direction: Direction) -> None:
        """Drop everything sent that way. Repairing it closes the connections that lost any."""
        await self._add(proxy, "timeout", direction, timeout=0)
        logger.info("%s loses what travels %s", proxy, direction)

    async def delay(self, proxy: str) -> None:
        for direction in ("upstream", "downstream"):
            await self._add(proxy, "latency", direction, latency=_LATENCY_MS, jitter=_JITTER_MS)

    async def repair_all(self) -> None:
        (await self._http.post("/reset")).raise_for_status()

    async def _add(self, proxy: str, toxic: str, direction: str, **attributes: int) -> None:
        body = {"type": toxic, "stream": direction, "attributes": attributes}
        (await self._http.post(f"/proxies/{proxy}/toxics", json=body)).raise_for_status()
