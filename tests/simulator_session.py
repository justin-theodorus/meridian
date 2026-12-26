"""Trading on a running live Simulator through the gateway's adapter, on a market the test sets.

The market is a bid of 1 at 100 and an ask of 2 at 101 until the test moves it.
"""

import asyncio
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from fake_binance import FakeBinance, depth_update

from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import (
    FillReported,
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
    VenueUpdate,
)
from meridian.recorder import RecorderConfig
from meridian.simulator.service import SimulatorConfig, serve

TIMEOUT_SECONDS = 15
ALICE = UUID(int=1)
BOB = UUID(int=2)


def limit(account: UUID, order_id: str, side: Side, price: str, quantity: str = "1") -> VenueOrder:
    return VenueOrder(
        ref=VenueOrderRef(account, order_id),
        symbol=Symbol.BTCUSDT,
        side=side,
        type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        price=Decimal(price),
        quantity=Decimal(quantity),
    )


def market(account: UUID, order_id: str, side: Side, quantity: str = "1") -> VenueOrder:
    order = ioc(account, order_id, side, "1", quantity)
    return replace(order, type=OrderType.MARKET, price=None)


def ioc(account: UUID, order_id: str, side: Side, price: str, quantity: str = "1") -> VenueOrder:
    return replace(limit(account, order_id, side, price, quantity), time_in_force=TimeInForce.IOC)


@dataclass
class Session:
    """A gateway's view of a running Simulator, and the market it follows."""

    binance: FakeBinance
    venue: SimulatorVenue
    http: httpx.AsyncClient

    async def state(self, ref: VenueOrderRef) -> dict[str, Any]:
        path = f"/v1/accounts/{ref.account_id}/orders/{ref.venue_client_order_id}"
        response = await self.http.get(path)
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        return answer

    async def balances(self, account: UUID) -> dict[str, Decimal]:
        response = await self.http.get(f"/v1/accounts/{account}/balances")
        return {k: Decimal(v) for k, v in response.raise_for_status().json()["balances"].items()}

    async def sync_books(self) -> None:
        """Wait until the Simulator has a book for both symbols, so it takes orders."""
        async with asyncio.timeout(TIMEOUT_SECONDS):
            while not self.binance.streams_requested:
                await asyncio.sleep(0.01)
            for symbol in Symbol:
                self.binance.send(depth_update(symbol, 101, 101, bids=[("99", "1")]))
                # A new ID each time, because one placed before would not need a book.
                probe = limit(UUID(int=99), f"probe-{uuid4()}", Side.BUY, "1")
                await self.submit_once_synced(replace(probe, symbol=symbol))

    async def submit_once_synced(self, order: VenueOrder) -> None:
        while True:
            try:
                return await self.venue.submit(order)
            except VenueRejectedError:
                await asyncio.sleep(0.01)


async def submit_until_refused(session: Session) -> None:
    for n in range(1000):
        await session.venue.submit(limit(ALICE, f"until-refused-{n}", Side.BUY, "50"))
        await asyncio.sleep(0.005)


@dataclass
class LocalSession(Session):
    """The Simulator runs in the test's own event loop."""

    config: SimulatorConfig
    service: asyncio.Task[None]


def config_for(binance: FakeBinance, tape: Path, bus: str | None = None) -> SimulatorConfig:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    feed = RecorderConfig(
        tape_directory=tape,
        stream_url=f"ws://127.0.0.1:{binance.port}",
        rest_url=f"http://127.0.0.1:{binance.port}",
        initial_backoff_seconds=0.05,
        max_backoff_seconds=0.1,
    )
    return SimulatorConfig(feed=feed, port=port, kafka_bootstrap_servers=bus)


async def start_process(config: SimulatorConfig) -> asyncio.subprocess.Process:
    """Start the Simulator as deployed, so that it can be killed."""
    queue_model = config.queue_model
    chosen = {"MERIDIAN_SIMULATOR_QUEUE_MODEL": queue_model.name.lower()} if queue_model else {}
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "meridian.simulator",
        env={
            "MERIDIAN_TAPE_DIR": str(config.feed.tape_directory),
            "MERIDIAN_STREAM_URL": config.feed.stream_url,
            "MERIDIAN_REST_URL": config.feed.rest_url,
            "MERIDIAN_SIMULATOR_PORT": str(config.port),
            "MERIDIAN_SIMULATOR_SEGMENT_BYTES": str(config.segment_bytes),
            **chosen,
        },
    )


async def until_up(http: httpx.AsyncClient) -> None:
    async with asyncio.timeout(TIMEOUT_SECONDS):
        while True:
            try:
                await http.get("/healthz")
                return
            except httpx.TransportError:
                await asyncio.sleep(0.01)


@asynccontextmanager
async def running(
    tape: Path, *, is_synced: bool = True, bus: str | None = None
) -> AsyncIterator[LocalSession]:
    binance = FakeBinance(is_ticking=False)
    async with binance.running():
        config = config_for(binance, tape, bus)
        url = f"http://{config.host}:{config.port}"
        stop = asyncio.Event()
        service = asyncio.create_task(serve(config, stop))
        async with SimulatorVenue(url) as venue, httpx.AsyncClient(base_url=url) as http:
            await until_up(http)
            session = LocalSession(binance, venue, http, config, service)
            async with asyncio.timeout(TIMEOUT_SECONDS):
                if is_synced:
                    await session.sync_books()
                yield session
                stop.set()
                if not service.done():
                    await service


async def take(venue: SimulatorVenue, count: int) -> list[VenueUpdate]:
    """The next updates, dealing with each before asking for another."""
    updates: list[VenueUpdate] = []
    async with asyncio.timeout(TIMEOUT_SECONDS):
        async for update in venue.updates():
            updates.append(update)
            if len(updates) == count:
                break
    return updates


async def fills(venue: SimulatorVenue, count: int) -> list[FillReported]:
    updates = await take(venue, count)
    assert all(isinstance(update, FillReported) for update in updates), updates
    return [update for update in updates if isinstance(update, FillReported)]
