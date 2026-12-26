"""Submits an Order to a gateway process that dies from SIGKILL part way through the send."""

import multiprocessing
import os
import signal
from asyncio import Event
from collections.abc import AsyncIterator
from enum import Enum, auto
from multiprocessing.connection import Connection

from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway.venue import Venue, VenueOrder, VenueOrderRef, VenueUpdate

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

    async def cancel(self, ref: VenueOrderRef) -> None:
        raise AssertionError(f"nothing was canceled, but {ref} was")

    async def updates(self) -> AsyncIterator[VenueUpdate]:
        await Event().wait()
        yield  # type: ignore[misc]  # Never reached; makes this a generator.


def submit_and_kill(
    database_url: str, trader: Trader, kill_point: KillPoint, *, key: str
) -> VenueOrder | None:
    """Submit through a gateway process killed at `kill_point`; return the Order if it was sent."""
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
) -> None:
    venue = _LethalVenue(kill_point, wire)
    app = create_app(
        GatewaySettings(database_url=database_url, master_key=MASTER_KEY), {Venue.SIMULATOR: venue}
    )
    with TestClient(app, base_url=GATEWAY_URL, cookies=cookies) as client:
        Trader(client, account_id).submit(key=key)
