"""Submits an Order to a gateway process that dies from SIGKILL part way through the send."""

import multiprocessing
import os
import signal
from asyncio import Event
from collections.abc import AsyncGenerator
from enum import Enum, auto
from multiprocessing.connection import Connection
from typing import Any

from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway.binance_testnet import BinanceTestnet
from meridian.gateway.venue import (
    Symbol,
    Venue,
    VenueCredentials,
    VenueOrder,
    VenueOrderRef,
    VenueUpdate,
)

from .conftest import GATEWAY_URL, MASTER_KEY
from .trader import Trader

TIMEOUT_SECONDS = 30


class KillPoint(Enum):
    BEFORE_SEND = auto()
    BEFORE_ACKNOWLEDGEMENT = auto()


class _LethalVenue:
    """Kills the gateway that submits to it. `wire` carries what was sent before that."""

    def __init__(self, kill_point: KillPoint, wire: Connection) -> None:
        self._kill_point = kill_point
        self._wire = wire

    async def submit(self, order: VenueOrder) -> None:
        if self._kill_point is KillPoint.BEFORE_ACKNOWLEDGEMENT:
            self._wire.send(order)
        os.kill(os.getpid(), signal.SIGKILL)

    async def has_order(self, order: VenueOrder) -> bool:
        raise AssertionError(f"nothing to recover yet, but {order} was looked up")

    async def cancel(self, ref: VenueOrderRef, symbol: Symbol) -> None:
        raise AssertionError(f"nothing was canceled, but {ref} was")

    async def updates(self) -> AsyncGenerator[VenueUpdate]:
        await Event().wait()
        yield  # type: ignore[misc]  # Never reached; makes this a generator.

    def waiting_since(self) -> None:
        return None


class _LethalTestnet(BinanceTestnet):
    """Kills the gateway that places an order on the testnet at these URLs, or on a fake there."""

    def __init__(self, kill_point: KillPoint, urls: tuple[str, str]) -> None:
        super().__init__(*urls)
        self._kill_point = kill_point

    async def place_order(self, credentials: VenueCredentials, order: VenueOrder) -> None:
        if self._kill_point is KillPoint.BEFORE_ACKNOWLEDGEMENT:
            await super().place_order(credentials, order)
        os.kill(os.getpid(), signal.SIGKILL)


def submit_and_kill(
    database_url: str,
    trader: Trader,
    kill_point: KillPoint,
    *,
    key: str,
    body: dict[str, Any] | None = None,
    testnet_urls: tuple[str, str] | None = None,
) -> VenueOrder | None:
    """Submit through a gateway process killed at `kill_point`; return the Order if it was sent.

    With `testnet_urls` the Order really goes to that testnet, and nothing is returned.
    """
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_run,
        args=(
            database_url,
            trader.account_id,
            dict(trader.client.cookies),
            key,
            kill_point,
            sender,
            body,
            testnet_urls,
        ),
    )
    process.start()
    sender.close()
    process.join(TIMEOUT_SECONDS)
    if process.is_alive():
        process.kill()
        raise AssertionError("the gateway was not killed by its submit")
    assert process.exitcode == -signal.SIGKILL
    with receiver:
        try:
            order: VenueOrder = receiver.recv()
        except EOFError:
            return None
        return order


def _run(
    database_url: str,
    account_id: str,
    cookies: dict[str, str],
    key: str,
    kill_point: KillPoint,
    wire: Connection,
    body: dict[str, Any] | None,
    testnet_urls: tuple[str, str] | None,
) -> None:
    venue = _LethalVenue(kill_point, wire)
    app = create_app(
        GatewaySettings(database_url=database_url, master_key=MASTER_KEY),
        {Venue.SIMULATOR: venue},
        _LethalTestnet(kill_point, testnet_urls) if testnet_urls else None,
    )
    with TestClient(app, base_url=GATEWAY_URL, cookies=cookies) as client:
        Trader(client, account_id).submit(body, key=key)
