"""A Venue that does only what a test scripts, driven from the test's thread."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from threading import Event

from anyio.from_thread import BlockingPortal

from meridian.gateway.venue import (
    AcceptanceReported,
    CancelReported,
    ExpiryReported,
    FillReported,
    Symbol,
    VenueOrder,
    VenueOrderRef,
    VenueUpdate,
)

TIMEOUT_SECONDS = 10


class DuplicateOrderError(Exception):
    """An open Order already has this Venue client order ID."""


class FakeVenue:
    def __init__(self) -> None:
        self.portal: BlockingPortal | None = None
        """The running gateway's event loop, or None while no gateway is running."""
        self.submitted: list[VenueOrder] = []
        """Every submit a gateway made, whatever became of it."""
        self.placed: list[VenueOrder] = []
        """Every submit the Venue accepted."""
        self.lookups: list[VenueOrderRef] = []
        self.cancel_requests: list[VenueOrderRef] = []
        self.next_submit_error: Exception | None = None
        """Raised by the next submit, which is not placed."""
        self.next_lookup_error: Exception | None = None
        self.next_cancel_error: Exception | None = None
        self.next_updates_error: Exception | None = None
        self.is_next_cancel_unanswered = False
        self.updates_wait_since: float | None = None
        """What the gateway is told about how far behind it is."""
        self.submit_arrived = Event()
        self.cancel_arrived = Event()
        self._may_acknowledge = asyncio.Event()
        self._may_acknowledge.set()
        self._updates: asyncio.Queue[VenueUpdate] = asyncio.Queue()
        self._fill_ids = count(1)
        self._open_quantities: dict[VenueOrderRef, Decimal] = {}

    # The Venue interface, called by the gateway.

    async def submit(self, order: VenueOrder) -> None:
        self.submitted.append(order)
        error, self.next_submit_error = self.next_submit_error, None
        if error is None:
            self.place(order)
        self.submit_arrived.set()
        await self._may_acknowledge.wait()
        if error is not None:
            raise error

    async def has_order(self, order: VenueOrder) -> bool:
        self.lookups.append(order.ref)
        error, self.next_lookup_error = self.next_lookup_error, None
        if error is not None:
            raise error
        return any(placed.ref == order.ref for placed in self.placed)

    async def cancel(self, ref: VenueOrderRef, symbol: Symbol) -> None:
        self.cancel_requests.append(ref)
        self.cancel_arrived.set()
        if self.is_next_cancel_unanswered:
            self.is_next_cancel_unanswered = False
            await asyncio.Event().wait()
        error, self.next_cancel_error = self.next_cancel_error, None
        if error is not None:
            raise error

    async def updates(self) -> AsyncGenerator[VenueUpdate]:
        while True:
            update = await self._updates.get()
            yield update
            self._updates.task_done()
            error, self.next_updates_error = self.next_updates_error, None
            if error is not None:
                raise error

    def waiting_since(self) -> float | None:
        return self.updates_wait_since

    # The script, called by the test.

    def place(self, order: VenueOrder) -> None:
        """Accept a submit, refusing a used Venue client order ID only while it is open.

        That is Binance's rule, so a second submit of a filled Order is placed again.
        """
        if order.ref in self._open_quantities:
            raise DuplicateOrderError(order.ref)
        self.placed.append(order)
        self._open_quantities[order.ref] = order.quantity

    def disconnect(self) -> None:
        """Forget the stopped gateway's event loop. Later updates wait for the next gateway."""
        self.portal = None
        self._may_acknowledge = asyncio.Event()
        self._may_acknowledge.set()
        self._updates = asyncio.Queue()

    def wait_for_cancel(self) -> None:
        assert self.cancel_arrived.wait(TIMEOUT_SECONDS), "no cancel request arrived"

    def hold_acknowledgements(self) -> None:
        self._running_portal().call(self._may_acknowledge.clear)

    def release_acknowledgements(self) -> None:
        self._running_portal().call(self._may_acknowledge.set)

    def fill(
        self,
        ref: VenueOrderRef,
        quantity: str,
        *,
        price: str = "60000",
        fill_id: str | None = None,
        filled_at: datetime | None = None,
        fee_asset: str = "USDT",
        is_maker: bool | None = None,
    ) -> str:
        venue_fill_id = fill_id or f"fill-{next(self._fill_ids)}"
        remaining = self._open_quantities.pop(ref, Decimal(0)) - Decimal(quantity)
        if remaining > 0:
            self._open_quantities[ref] = remaining
        self._report(
            FillReported(
                ref=ref,
                venue_fill_id=venue_fill_id,
                price=Decimal(price),
                quantity=Decimal(quantity),
                fee=Decimal("0.01"),
                fee_asset=fee_asset,
                filled_at=filled_at or datetime.now(UTC),
                is_maker=is_maker,
            )
        )
        return venue_fill_id

    def accept(self, ref: VenueOrderRef) -> None:
        self._report(AcceptanceReported(ref))

    def confirm_cancel(self, ref: VenueOrderRef, *, reason: str | None = None) -> None:
        self._open_quantities.pop(ref, None)
        self._report(CancelReported(ref, reason))

    def expire(self, ref: VenueOrderRef) -> None:
        self._open_quantities.pop(ref, None)
        self._report(ExpiryReported(ref))

    def _report(self, update: VenueUpdate) -> None:
        """Deliver an update and wait until the gateway, if one is running, has dealt with it."""
        if self.portal is None:
            self._updates.put_nowait(update)
            return

        async def deliver() -> None:
            await self._updates.put(update)
            await asyncio.wait_for(self._updates.join(), TIMEOUT_SECONDS)

        self._running_portal().call(deliver)

    def _running_portal(self) -> BlockingPortal:
        assert self.portal is not None, "the gateway is not running"
        return self.portal
