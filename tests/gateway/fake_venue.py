"""A Venue that does only what a test scripts, driven from the test's thread."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from threading import Event

from anyio.from_thread import BlockingPortal

from meridian.gateway.venue import (
    CancelReported,
    ExpiryReported,
    FillReported,
    VenueOrder,
    VenueOrderRef,
    VenueUpdate,
)

TIMEOUT_SECONDS = 10


class FakeVenue:
    def __init__(self) -> None:
        self.portal: BlockingPortal | None = None
        """The running gateway's event loop, set once the gateway has started."""
        self.submitted: list[VenueOrder] = []
        self.cancel_requests: list[VenueOrderRef] = []
        self.next_submit_error: Exception | None = None
        self.next_cancel_error: Exception | None = None
        self.next_updates_error: Exception | None = None
        self.submit_arrived = Event()
        self._may_acknowledge = asyncio.Event()
        self._may_acknowledge.set()
        self._updates: asyncio.Queue[VenueUpdate] = asyncio.Queue()
        self._fill_ids = count(1)

    # The Venue interface, called by the gateway.

    async def submit(self, order: VenueOrder) -> None:
        self.submitted.append(order)
        self.submit_arrived.set()
        await self._may_acknowledge.wait()
        error, self.next_submit_error = self.next_submit_error, None
        if error is not None:
            raise error

    async def cancel(self, ref: VenueOrderRef) -> None:
        self.cancel_requests.append(ref)
        error, self.next_cancel_error = self.next_cancel_error, None
        if error is not None:
            raise error

    async def updates(self) -> AsyncIterator[VenueUpdate]:
        while True:
            update = await self._updates.get()
            yield update
            self._updates.task_done()
            error, self.next_updates_error = self.next_updates_error, None
            if error is not None:
                raise error

    # The script, called by the test.

    def hold_acknowledgements(self) -> None:
        self._running_portal().call(self._may_acknowledge.clear)

    def release_acknowledgements(self) -> None:
        self._running_portal().call(self._may_acknowledge.set)

    def fill(
        self, ref: VenueOrderRef, quantity: str, *, price: str = "60000", fill_id: str | None = None
    ) -> str:
        venue_fill_id = fill_id or f"fill-{next(self._fill_ids)}"
        self._report(
            FillReported(
                ref=ref,
                venue_fill_id=venue_fill_id,
                price=Decimal(price),
                quantity=Decimal(quantity),
                fee=Decimal("0.01"),
                fee_asset="USDT",
                filled_at=datetime.now(UTC),
            )
        )
        return venue_fill_id

    def confirm_cancel(self, ref: VenueOrderRef, *, reason: str | None = None) -> None:
        self._report(CancelReported(ref, reason))

    def expire(self, ref: VenueOrderRef) -> None:
        self._report(ExpiryReported(ref))

    def _report(self, update: VenueUpdate) -> None:
        """Deliver an update and wait until the gateway has dealt with it."""

        async def deliver() -> None:
            await self._updates.put(update)
            await asyncio.wait_for(self._updates.join(), TIMEOUT_SECONDS)

        self._running_portal().call(deliver)

    def _running_portal(self) -> BlockingPortal:
        assert self.portal is not None, "the gateway is not running"
        return self.portal
