"""Sends Orders to their Account's Venue and records what the Venue reports back."""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import psycopg

from meridian.gateway._order_status import (
    IllegalTransitionError,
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

    def adapter(self, venue: Venue) -> VenueAdapter:
        try:
            return self._adapters[venue]
        except KeyError:
            raise VenueNotConnectedError(venue) from None

    async def send(self, venue: Venue, order: VenueOrder) -> None:
        """Place a saved Order. A failure is logged and leaves the Order in its saved status."""
        try:
            adapter = self.adapter(venue)
            try:
                await adapter.submit(order)
            except VenueRejectedError as rejection:
                await self._reject(order.ref, rejection.reason)
                return
            status = await self._acknowledge(order.ref)
            if status is OrderStatus.PENDING_CANCEL:
                # The cancel was requested mid-send, so it may have reached the Venue first.
                await adapter.cancel(order.ref)
        except IllegalTransitionError:
            pass  # Already logged where it was refused.
        except Exception:
            logger.exception("Order %s: the outcome of its send is unknown", order.ref)

    async def cancel(self, venue: Venue, ref: VenueOrderRef) -> None:
        """Pass on a saved cancel request. A failure is logged; the caller may ask again."""
        try:
            await self.adapter(venue).cancel(ref)
        except Exception:
            logger.exception("Order %s: its cancel request failed", ref)

    async def _acknowledge(self, ref: VenueOrderRef) -> OrderStatus | None:
        """Record that the Venue holds the Order, and return its status."""
        async with self._database.transaction(account_id=ref.account_id) as connection:
            order = await _lock_order(connection, ref)
            if order is None or order.status is not OrderStatus.PENDING_SEND:
                return None if order is None else order.status
            await _save(connection, ref, order, OrderStatus.ACCEPTED)
            return OrderStatus.ACCEPTED

    async def _reject(self, ref: VenueOrderRef, reason: str) -> None:
        async with self._database.transaction(account_id=ref.account_id) as connection:
            order = await _lock_order(connection, ref)
            if order is not None:
                await _save(connection, ref, order, OrderStatus.REJECTED, reason=reason)

    async def _follow(self, venue: Venue, adapter: VenueAdapter) -> None:
        while True:
            try:
                async for update in adapter.updates():
                    await self._record_until_saved(venue, update)
                logger.warning("The update stream of %s ended; reconnecting", venue)
            except Exception:
                logger.exception("The update stream of %s failed; reconnecting", venue)
            await asyncio.sleep(RETRY_SECONDS)

    async def _record_until_saved(self, venue: Venue, update: VenueUpdate) -> None:
        while True:
            try:
                await self._record(venue, update)
            except IllegalTransitionError:
                logger.error("Venue update dropped: %s", update)
            except psycopg.OperationalError:
                logger.exception("Database unavailable; retrying a Venue update")
                await asyncio.sleep(RETRY_SECONDS)
                continue
            except Exception:
                logger.exception("Venue update dropped: %s", update)
            return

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


async def _lock_order(connection: Connection, ref: VenueOrderRef) -> _OrderState | None:
    cursor = await connection.execute(
        """
        SELECT id, status, quantity, filled_quantity FROM orders
        WHERE venue_client_order_id = %s AND account_id = %s FOR UPDATE
        """,
        (ref.client_order_id, ref.account_id),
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
        logger.info("Fill %s was already recorded", fill.venue_fill_id)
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


async def _save(
    connection: Connection,
    ref: VenueOrderRef,
    order: _OrderState,
    status: OrderStatus,
    *,
    filled_quantity: Decimal | None = None,
    reason: str | None = None,
) -> None:
    check_transition(order.id, order.status, status)
    await connection.execute(
        """
        UPDATE orders SET status = %s, filled_quantity = %s, reason = %s, updated_at = now()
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
