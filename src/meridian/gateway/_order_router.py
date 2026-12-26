"""Sends Orders to their Account's Venue and records what the Venue reports back."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from uuid import UUID

import psycopg

from meridian.gateway._order_status import (
    OrderStatus,
    check_transition,
)
from meridian.gateway.database import Connection, GatewayDatabase
from meridian.gateway.venue import (
    CancelReported,
    ExpiryReported,
    FillReported,
    Venue,
    VenueAdapter,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
    VenueUpdate,
)

RETRY_SECONDS = 1.0
VENUE_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)


class VenueNotConnectedError(Exception):
    """This gateway has no adapter for the Account's Venue."""


@dataclass(frozen=True, slots=True)
class _OrderState:
    id: UUID
    status: OrderStatus
    quantity: Decimal
    filled_quantity: Decimal


class OrderRouter:
    def __init__(self, database: GatewayDatabase, adapters: Mapping[Venue, VenueAdapter]) -> None:
        self._database = database
        self._adapters = dict(adapters)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Follow every Venue's updates until the context ends."""
        followers = [
            asyncio.create_task(self._follow(venue, adapter), name=f"follow {venue}")
            for venue, adapter in self._adapters.items()
        ]
        try:
            yield
        finally:
            for follower in followers:
                follower.cancel()
            await asyncio.gather(*followers, return_exceptions=True)

    def require_connected(self, venue: Venue) -> None:
        if venue not in self._adapters:
            raise VenueNotConnectedError(venue)

    async def send(self, venue: Venue, order: VenueOrder) -> None:
        """Place a saved Order and record the Venue's answer."""
        ref = order.ref
        is_acknowledged = False
        try:
            async with asyncio.timeout(VENUE_TIMEOUT_SECONDS):
                await self._adapters[venue].submit(order)
            is_acknowledged = True
        except VenueRejectedError as rejection:
            reason = rejection.reason
            await _save_when_possible(ref, lambda: self._reject(ref, reason))
            return
        except Exception:
            logger.exception("Order %s: the outcome of its send is unknown", ref)

        async def finish_send() -> None:
            # A cancel requested mid-send may have reached the Venue before the Order did.
            if await self._finish_send(ref, is_acknowledged) is OrderStatus.PENDING_CANCEL:
                await self.cancel(venue, ref)

        await _save_when_possible(ref, finish_send)

    async def cancel(self, venue: Venue, ref: VenueOrderRef) -> None:
        """Pass on a saved cancel request. A failure is logged; the caller may ask again."""
        try:
            async with asyncio.timeout(VENUE_TIMEOUT_SECONDS):
                await self._adapters[venue].cancel(ref)
        except Exception:
            logger.exception("Order %s: its cancel request failed", ref)

    async def _finish_send(self, ref: VenueOrderRef, is_acknowledged: bool) -> OrderStatus | None:
        """Record an acknowledgement, if there was one, and return the Order's status."""
        async with self._database.transaction(account_id=ref.account_id) as connection:
            order = await _lock_order(connection, ref)
            if order is None:
                return None
            if is_acknowledged and order.status is OrderStatus.PENDING_SEND:
                await _save(connection, ref, order, OrderStatus.ACCEPTED)
                return OrderStatus.ACCEPTED
            if is_acknowledged:
                await _mark_acknowledged(connection, ref)
            return order.status

    async def _reject(self, ref: VenueOrderRef, reason: str) -> None:
        async with self._database.transaction(account_id=ref.account_id) as connection:
            order = await _lock_order(connection, ref)
            if order is not None:
                await _save(connection, ref, order, OrderStatus.REJECTED, reason=reason)

    async def _follow(self, venue: Venue, adapter: VenueAdapter) -> None:
        while True:
            try:
                async for update in adapter.updates():
                    await _save_when_possible(update, partial(self._record, venue, update))
                logger.warning("The update stream of %s ended; reconnecting", venue)
            except Exception:
                logger.exception("The update stream of %s failed; reconnecting", venue)
            await asyncio.sleep(RETRY_SECONDS)

    async def _record(self, venue: Venue, update: VenueUpdate) -> None:
        async with self._database.transaction(account_id=update.ref.account_id) as connection:
            order = await _lock_order(connection, update.ref)
            if order is None:
                logger.error("%s reported an unknown Order: %s", venue, update)
                return
            match update:
                case FillReported():
                    await _record_fill(connection, venue, order, update)
                case CancelReported(reason=reason):
                    await _record_end(
                        connection, update.ref, order, OrderStatus.CANCELED, reason=reason
                    )
                case ExpiryReported():
                    await _record_end(connection, update.ref, order, OrderStatus.EXPIRED)


async def _save_when_possible(subject: object, save: Callable[[], Awaitable[None]]) -> None:
    """Run `save`, waiting out a database outage. What it refuses is logged and dropped."""
    while True:
        try:
            await save()
        except psycopg.OperationalError:
            logger.exception("Database unavailable; will save again: %s", subject)
            await asyncio.sleep(RETRY_SECONDS)
        except Exception:
            logger.exception("Dropped what the Venue reported: %s", subject)
            return
        else:
            return


async def _lock_order(connection: Connection, ref: VenueOrderRef) -> _OrderState | None:
    cursor = await connection.execute(
        """
        SELECT id, status, quantity, filled_quantity FROM orders
        WHERE venue_client_order_id = %s AND account_id = %s FOR UPDATE
        """,
        (ref.venue_client_order_id, ref.account_id),
    )
    row = await cursor.fetchone()
    return None if row is None else _OrderState(**{**row, "status": OrderStatus(row["status"])})


async def _record_fill(
    connection: Connection, venue: Venue, order: _OrderState, fill: FillReported
) -> None:
    inserted = await connection.execute(
        """
        INSERT INTO fills (order_id, account_id, venue, venue_fill_id, price, quantity, fee,
                           fee_asset, filled_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (venue, venue_fill_id) DO NOTHING
        """,
        (
            order.id,
            fill.ref.account_id,
            venue.value,
            fill.venue_fill_id,
            fill.price,
            fill.quantity,
            fill.fee,
            fill.fee_asset,
            fill.filled_at,
        ),
    )
    if inserted.rowcount == 0:
        recorded = await connection.execute(
            "SELECT 1 FROM fills WHERE venue = %s AND venue_fill_id = %s AND order_id = %s",
            (venue.value, fill.venue_fill_id, order.id),
        )
        if await recorded.fetchone() is None:
            logger.error("Fill dropped, its ID belongs to another Order's fill: %s", fill)
        return
    filled_quantity = order.filled_quantity + fill.quantity
    if filled_quantity >= order.quantity:
        target = OrderStatus.FILLED
    elif order.status is OrderStatus.PENDING_CANCEL:
        target = OrderStatus.PENDING_CANCEL
    else:
        target = OrderStatus.PARTIALLY_FILLED
    await _save(connection, fill.ref, order, target, filled_quantity=filled_quantity)


async def _record_end(
    connection: Connection,
    ref: VenueOrderRef,
    order: _OrderState,
    status: OrderStatus,
    *,
    reason: str | None = None,
) -> None:
    if order.status is not status:  # Otherwise the Venue delivered the same end again.
        await _save(connection, ref, order, status, reason=reason)


async def _mark_acknowledged(connection: Connection, ref: VenueOrderRef) -> None:
    await connection.execute(
        """
        UPDATE orders SET acknowledged_at = coalesce(acknowledged_at, now())
        WHERE venue_client_order_id = %s AND account_id = %s
        """,
        (ref.venue_client_order_id, ref.account_id),
    )


async def _save(
    connection: Connection,
    ref: VenueOrderRef,
    order: _OrderState,
    status: OrderStatus,
    *,
    filled_quantity: Decimal | None = None,
    reason: str | None = None,
) -> None:
    """Move the Order on because of something its Venue reported, which also acknowledges it."""
    check_transition(order.id, order.status, status)
    await connection.execute(
        """
        UPDATE orders SET status = %s, filled_quantity = %s, reason = %s, updated_at = now(),
            acknowledged_at = coalesce(acknowledged_at, now())
        WHERE id = %s AND account_id = %s
        """,
        (
            status.value,
            order.filled_quantity if filled_quantity is None else filled_quantity,
            reason,
            order.id,
            ref.account_id,
        ),
    )
