"""A stand-in for Binance's public stream and REST hosts, with sequences the test controls."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import ServerConnection, broadcast, serve
from websockets.http11 import Request, Response

SYMBOLS = ("BTCUSDT", "ETHUSDT")


type Levels = list[tuple[str, str]]
"""Prices and sizes."""


def depth_update(
    symbol: str, first: int, last: int, *, bids: Levels | None = None, asks: Levels | None = None
) -> str:
    return json.dumps(
        {
            "stream": f"{symbol.lower()}@depth@100ms",
            "data": {
                "e": "depthUpdate",
                "E": 1_700_000_000_000 + last,
                "s": symbol,
                "U": first,
                "u": last,
                "b": [("100.00", str(last))] if bids is None else bids,
                "a": asks or [],
            },
        }
    )


def trade(
    symbol: str,
    trade_id: int,
    *,
    price: str = "100.50000000",
    size: str = "0.25000000",
    is_sell: bool = True,
) -> str:
    """A trade whose aggressor sold, or bought."""
    return json.dumps(
        {
            "stream": f"{symbol.lower()}@trade",
            "data": {
                "e": "trade",
                "E": 1_700_000_000_000,
                "s": symbol,
                "t": trade_id,
                "p": price,
                "q": size,
                "T": 1_700_000_000_000,
                "m": is_sell,
                "M": True,
            },
        }
    )


def snapshot(last_update_id: int) -> str:
    return json.dumps(
        {
            "lastUpdateId": last_update_id,
            "bids": [["100.00", "1.0"]],
            "asks": [["101.00", "2.0"]],
        }
    )


@dataclass
class FakeBinance:
    """Each symbol's book moves by one update ID per step, whether or not anyone is connected."""

    venue_sequence: dict[str, int] = field(default_factory=lambda: dict.fromkeys(SYMBOLS, 100))
    streams_requested: list[str] = field(default_factory=list)
    snapshots_served: list[str] = field(default_factory=list)
    refuse_snapshots: list[tuple[int, dict[str, str]]] = field(default_factory=list)
    """Status and headers for the next snapshot requests, before they succeed again."""
    is_ticking: bool = True
    """Without ticks, only what the test sends reaches the stream."""
    is_refusing_streams: bool = False
    port: int = 0
    """Any free one if 0."""
    _connections: set[ServerConnection] = field(default_factory=set)

    @asynccontextmanager
    async def running(self, host: str = "127.0.0.1") -> AsyncIterator[None]:
        async with serve(self._handle, host, self.port, process_request=self._respond) as server:
            self.port = next(iter(server.sockets)).getsockname()[1]
            ticker = asyncio.create_task(self._tick())
            try:
                yield
            finally:
                ticker.cancel()

    def send(self, *messages: str) -> None:
        for message in messages:
            broadcast(self._connections, message)

    def disconnect(self) -> None:
        """Cut every connection without a closing handshake, as a network failure does."""
        for connection in self._connections:
            connection.transport.abort()

    def stop_reading(self) -> None:
        """Stop answering on every connection, closing handshakes included, but keep them open."""
        for connection in self._connections:
            connection.transport.pause_reading()

    async def _handle(self, connection: ServerConnection) -> None:
        self._connections.add(connection)
        try:
            await connection.wait_closed()
        finally:
            self._connections.discard(connection)

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(0.01)
            if not self.is_ticking:
                continue
            for symbol in self.venue_sequence:
                self.venue_sequence[symbol] += 1
                last = self.venue_sequence[symbol]
                for message in (depth_update(symbol, last, last), trade(symbol, last)):
                    broadcast(self._connections, message)

    def _respond(self, connection: ServerConnection, request: Request) -> Response | None:
        url = urlsplit(request.path)
        query = parse_qs(url.query)
        if url.path == "/stream":
            if self.is_refusing_streams:
                return connection.respond(503, "")
            self.streams_requested += query["streams"][0].split("/")
            return None
        if url.path != "/api/v3/depth":
            return connection.respond(404, "")
        symbol = query["symbol"][0]
        if self.refuse_snapshots:
            status, headers = self.refuse_snapshots.pop(0)
            response = connection.respond(status, "{}")
            response.headers.update(headers)
            return response
        self.snapshots_served.append(symbol)
        return connection.respond(200, snapshot(self.venue_sequence[symbol]))


async def _run_until_killed(port: int) -> None:
    async with FakeBinance(port=port).running(host="0.0.0.0"):
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(_run_until_killed(int(sys.argv[1])))
