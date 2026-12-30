"""Sends Orders to their Account's Venue and records what the Venue reports back."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from uuid import UUID

import psycopg
from opentelemetry.trace import SpanKind, Status, StatusCode
from psycopg.rows import DictRow

from meridian.gateway._account_reader import VENUE_ORDER_COLUMNS, venue_order
from meridian.gateway._exposure import lock_exposure, lock_exposures, save_exposure, trading_day_of
from meridian.gateway._kill_switch_state import hold_kill_switches, is_blocked
from meridian.gateway._metrics import (
    ORDER_SENDS,
    ORDER_TO_ACK,
    UPDATES_BEHIND,
    VENUE_STREAM_FAILURES,
    SendOutcome,
)
from meridian.gateway._order_status import (
    FINAL_STATUSES,
    OrderStatus,
    check_transition,
)
from meridian.gateway._outbox import record_new_fill, record_order_change, record_venue_reset
from meridian.gateway._saved_cancels import OpenOrderRef, SavedCancels
from meridian.gateway._venue_grants import save_grant
from meridian.gateway.database import Connection, GatewayDatabase
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import (
    AcceptanceReported,
    CancelReported,
    ExpiryReported,
    FillReported,
    OrderType,
    ResetReported,
    Side,
    Symbol,
    UnknownOrderError,
    Venue,
    VenueAdapter,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
    VenueUpdate,
)
from meridian.telemetry import span

RETRY_SECONDS = 1.0
VENUE_TIMEOUT_SECONDS = 10.0
MARKET_ORDER_MAX_AGE_SECONDS = 10
"""Recovery sends no market Order this old, because nothing protects its price. It is as long as a
first send may take, so recovery trades no later than that, and a quick restart still sends."""
RESET_REASON = "venue reset"
TOO_OLD_REASON = "market Order too old to send"
CANCEL_REPEATS_PER_ROUND = 50
"""Per Venue, in each round of `OpenOrderCanceler`. That is 10 a second, well within the
testnet's rate limit, which submits share."""

logger = logging.getLogger(__name__)


class VenueNotConnectedError(Exception):
    """This gateway has no adapter for the Account's Venue."""


@dataclass(frozen=True, slots=True)
class _OrderState:
    id: UUID
    symbol: Symbol
    side: Side
    status: OrderStatus
    quantity: Decimal
    filled_quantity: Decimal
    is_acknowledged: bool
    traceparent: str | None
    """Of its submit. None for an Order from before there were traces."""


class OrderRouter:
    def __init__(
        self,
        database: GatewayDatabase,
        adapters: Mapping[Venue, VenueAdapter],
        marks: MarkSource,
    ) -> None:
        self._database = database
        self._adapters = dict(adapters)
        self._marks = marks
        self._unanswered: dict[VenueOrderRef, VenueOrder] = {}
        """The sends that ended without an answer, so that nothing here still submits them."""
        self._recovering: set[VenueOrderRef] = set()
        """Orders that a task is recovering. A cancel leaves that to it."""
        self._background: set[asyncio.Task[None]] = set()
        self._saved_cancels = SavedCancels()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Follow every Venue's updates and finish interrupted sends until the context ends.

        Stop any other gateway on this database first: a send it still has under way looks
        interrupted from here, and could be placed twice.
        """
        # Read before the first new submit, whose send is not an interrupted one.
        unacknowledged = await self._unacknowledged_orders()
        tasks = [
            asyncio.create_task(work, name=f"{purpose} {venue}")
            for venue, adapter in self._adapters.items()
            for purpose, work in (
                ("follow", self._follow(venue, adapter)),
                ("recover sends to", self._recover_sends(venue, unacknowledged.get(venue, []))),
            )
        ]
        for venue in self._adapters:
            UPDATES_BEHIND.labels(venue.value).set_function(
                partial(self._venue_seconds_behind, venue)
            )
        try:
            yield
        finally:
            for venue in self._adapters:
                UPDATES_BEHIND.labels(venue.value).set_function(lambda: 0)
            tasks += self._background
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @asynccontextmanager
    async def surviving_lost_commit(self) -> AsyncIterator[list[Callable[[], Awaitable[None]]]]:
        """Wrap a transaction whose commit may go through although its answer is lost.

        The transaction's last step appends what then has to happen. It runs only if the commit
        fails, and has to find out by itself whether the transaction was saved.
        """
        follow_ups: list[Callable[[], Awaitable[None]]] = []
        try:
            yield follow_ups
        except BaseException:
            if follow_ups:
                logger.warning("A commit failed; will find out whether it went through")
            for follow_up in follow_ups:
                self._run_in_background(follow_up())
            raise

    def _run_in_background(self, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def recover_submit(self, venue: Venue, order: VenueOrder) -> None:
        """Send an Order whose submit lost its commit's answer, if it was saved."""
        ref = order.ref

        async def outlast_submit() -> None:
            # The submit holds this lock until its transaction ends, which may still be under way.
            async with self._database.transaction(account_id=ref.account_id) as connection:
                await lock_exposure(connection, ref.account_id, order.symbol)

        await _save_when_possible(ref, outlast_submit)
        await self._recover_sends(venue, [order])

    async def recover_cancel(self, venue: Venue, ref: VenueOrderRef, symbol: Symbol) -> None:
        """Pass on a cancel request that lost its commit's answer, if it was saved."""

        async def end_if_requested() -> None:
            # Waits for the request's own transaction, which holds the Order's lock.
            async with self._database.transaction(account_id=ref.account_id) as connection:
                order = await _lock_order(connection, ref)
            if order is not None and order.status is OrderStatus.PENDING_CANCEL:
                await self.end(venue, ref, symbol)

        await _save_when_possible(ref, end_if_requested)

    def require_connected(self, venue: Venue) -> None:
        if venue not in self._adapters:
            raise VenueNotConnectedError(venue)

    async def send(
        self,
        venue: Venue,
        order: VenueOrder,
        *,
        traceparent: str | None = None,
        received_at: float | None = None,
    ) -> bool:
        """Place a saved Order and record the Venue's answer. False means there was none.

        `traceparent` continues that trace instead of the current one. `received_at` is when the
        submit arrived, by `time.perf_counter`.
        """
        with span(
            "send Order",
            kind=SpanKind.CLIENT,
            parent=traceparent,
            attributes={
                "meridian.order_id": order.ref.venue_client_order_id,
                "meridian.venue": venue.value,
            },
        ) as sending:
            outcome = await self._place(venue, order, received_at)
            sending.set_attribute("meridian.outcome", outcome)
            if outcome is SendOutcome.UNKNOWN:
                sending.set_status(Status(StatusCode.ERROR))
        ORDER_SENDS.labels(venue.value, outcome).inc()
        return outcome is not SendOutcome.UNKNOWN

    async def _place(
        self, venue: Venue, order: VenueOrder, received_at: float | None
    ) -> SendOutcome:
        ref = order.ref
        is_acknowledged = False
        try:
            async with asyncio.timeout(VENUE_TIMEOUT_SECONDS):
                await self._adapters[venue].submit(order)
            is_acknowledged = True
        except VenueRejectedError as rejection:
            reason = rejection.reason
            await _save_when_possible(ref, lambda: self._reject(ref, reason))
            return SendOutcome.REJECTED
        except Exception:
            logger.exception("Order %s: the outcome of its send is unknown", ref)
            if ref not in self._recovering:
                self._unanswered[ref] = order
        await self._finish_send(venue, ref, is_acknowledged, received_at)
        return SendOutcome.ACCEPTED if is_acknowledged else SendOutcome.UNKNOWN

    async def cancel(self, venue: Venue, ref: VenueOrderRef, symbol: Symbol) -> None:
        """Pass on a saved cancel request, unless that is under way.

        It is due again later, until the Order ends or the Venue keeps saying that it is not open.
        """
        if not self._saved_cancels.begin(venue, ref, symbol):
            return
        is_unknown = False
        try:
            async with asyncio.timeout(VENUE_TIMEOUT_SECONDS):
                await self._adapters[venue].cancel(ref, symbol)
        except UnknownOrderError:
            # Without an answer to its submit, only a lookup can say that it never arrived.
            is_unknown = ref not in self._unanswered and ref not in self._recovering
            logger.info("Order %s: not open at %s, so there is nothing to cancel", ref, venue)
        except Exception:
            logger.exception("Order %s: its cancel request failed; will repeat it", ref)
        finally:
            if not self._saved_cancels.finish(ref, is_unknown=is_unknown):
                logger.warning(
                    "Order %s: %s keeps saying that it is not open, but has not reported its end; "
                    "no longer repeating the cancel",
                    ref,
                    venue,
                )

    def expect_cancels(self, venue: Venue, orders: Collection[OpenOrderRef]) -> None:
        """Have these cancels passed on even if nothing else does. Call it before they are saved.

        Those that turn out not to have been saved are dropped when they are due.
        """
        for order in orders:
            self._saved_cancels.expect(venue, order.ref, order.symbol)

    def is_canceling(self, ref: VenueOrderRef) -> bool:
        """Whether the cancel of this Order is known here, and so is repeated by itself."""
        return ref in self._saved_cancels

    async def load_saved_cancels(self, venue: Venue) -> None:
        """Take over the cancels that an earlier gateway saved, and maybe never passed on."""
        if venue not in self._adapters:
            return
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                "SELECT account_id FROM accounts_with_open_orders() WHERE venue = %s",
                (venue.value,),
            )
            account_ids = [row["account_id"] for row in await cursor.fetchall()]
        for account_id in account_ids:
            async with self._database.transaction(account_id=account_id) as connection:
                orders = await _read_canceling(connection, account_id)
            for order in orders:
                self._saved_cancels.expect(venue, order.ref, order.symbol, is_due=True)

    async def due_cancels(self, venue: Venue) -> list[list[OpenOrderRef]]:
        """The cancels to repeat now, per Account, without those whose Order has ended."""
        accounts: dict[UUID, list[OpenOrderRef]] = {}
        for order in self._saved_cancels.due(
            venue, CANCEL_REPEATS_PER_ROUND, skipping=self._recovering
        ):
            accounts.setdefault(order.ref.account_id, []).append(order)
        due: list[list[OpenOrderRef]] = []
        for account_id, orders in accounts.items():
            async with self._database.transaction(account_id=account_id) as connection:
                canceling = await _lock_canceling(connection, account_id, orders)
            for order in orders:
                if order.ref.venue_client_order_id not in canceling:
                    self._saved_cancels.forget(order.ref)
            due.append([each for each in orders if each.ref.venue_client_order_id in canceling])
        return due

    async def end(self, venue: Venue, ref: VenueOrderRef, symbol: Symbol) -> None:
        """Pass on a saved cancel request, or end the Order if its Venue never got it."""
        # Taken out meanwhile, so that repeated requests do not each look it up.
        unanswered = self._unanswered.pop(ref, None)
        if unanswered is not None:
            is_recovered = False
            self._recovering.add(ref)
            try:
                is_recovered = await self._recover_send(venue, unanswered)
            finally:
                self._recovering.discard(ref)
                if not is_recovered:
                    self._unanswered[ref] = unanswered
            if is_recovered:
                return
        await self.cancel(venue, ref, symbol)

    async def _unacknowledged_orders(self) -> dict[Venue, list[VenueOrder]]:
        """The Orders whose send was interrupted, oldest first within each Account."""
        async with self._database.transaction() as connection:
            cursor = await connection.execute("SELECT * FROM accounts_with_unacknowledged_orders()")
            accounts = await cursor.fetchall()
        orders: dict[Venue, list[VenueOrder]] = {}
        for account in accounts:
            async with self._database.transaction(account_id=account["account_id"]) as connection:
                found = await _read_unacknowledged(connection, account["account_id"])
            orders.setdefault(Venue(account["venue"]), []).extend(found)
        return orders

    async def _recover_sends(self, venue: Venue, orders: list[VenueOrder]) -> None:
        refs = {order.ref for order in orders}
        self._recovering |= refs
        while orders:
            orders = [order for order in orders if not await self._recover_send(venue, order)]
            if orders:
                await asyncio.sleep(RETRY_SECONDS)
        self._recovering -= refs

    async def _recover_send(self, venue: Venue, order: VenueOrder) -> bool:
        """Resend the Order only if its Venue confirms it has none. False means try again."""
        ref = order.ref
        try:
            async with asyncio.timeout(VENUE_TIMEOUT_SECONDS):
                is_placed = await self._adapters[venue].has_order(order)
            resend = None if is_placed else await self._prepare_resend(ref)
        except Exception:
            logger.exception("Order %s: its lookup failed; will look it up again", ref)
            return False
        if is_placed:
            await self._finish_send(venue, ref, is_acknowledged=True)
            return True
        if resend is None:
            return True
        logger.warning("Order %s: %s does not have it; sending it again", ref, venue)
        return await self.send(venue, order, traceparent=resend.traceparent)

    async def _prepare_resend(self, ref: VenueOrderRef) -> _OrderState | None:
        """Return an Order its Venue lacks if it is to be sent again.

        One with a cancel requested ends here, and so do one that a Kill switch blocks and a market
        Order that is too old.
        """
        async with self._database.transaction(account_id=ref.account_id) as connection:
            await hold_kill_switches(connection, ref.account_id)
            is_halted = await is_blocked(connection, ref.account_id)
            order = await _lock_order(connection, ref)
            if order is None or order.is_acknowledged:
                return None
            if order.status is OrderStatus.PENDING_CANCEL or (
                is_halted and order.status is OrderStatus.PENDING_SEND
            ):
                reason = "canceled before it was placed"
                await _save(connection, ref, order, OrderStatus.CANCELED, reason=reason)
                self._saved_cancels.forget(ref)
                return None
            if order.status is not OrderStatus.PENDING_SEND:
                return None
            if await _is_too_old(connection, ref.account_id, order.id):
                logger.warning("Order %s: not sent again, because it is a market Order", ref)
                await _save(connection, ref, order, OrderStatus.CANCELED, reason=TOO_OLD_REASON)
                return None
            return order

    async def _finish_send(
        self,
        venue: Venue,
        ref: VenueOrderRef,
        is_acknowledged: bool,
        received_at: float | None = None,
    ) -> None:
        async def finish() -> None:
            # A cancel requested mid-send may have reached the Venue before the Order did.
            order = await self._save_send(ref, is_acknowledged)
            if is_acknowledged and received_at is not None:
                ORDER_TO_ACK.labels(venue.value).observe(time.perf_counter() - received_at)
            if order is not None and order.status is OrderStatus.PENDING_CANCEL:
                await self.cancel(venue, ref, order.symbol)

        await _save_when_possible(ref, finish)

    async def _save_send(self, ref: VenueOrderRef, is_acknowledged: bool) -> _OrderState | None:
        """Record an acknowledgement, if there was one, and return the Order as it was before."""
        async with self._database.transaction(account_id=ref.account_id) as connection:
            order = await _lock_order(connection, ref)
            if order is None:
                return None
            if is_acknowledged and order.status is OrderStatus.PENDING_SEND:
                await _save(connection, ref, order, OrderStatus.ACCEPTED)
            elif is_acknowledged and not order.is_acknowledged:
                await _mark_acknowledged(connection, ref, order)
            return order

    async def _reject(self, ref: VenueOrderRef, reason: str) -> None:
        async with self._database.transaction(account_id=ref.account_id) as connection:
            order = await _lock_order(connection, ref)
            if order is not None:
                await _save(connection, ref, order, OrderStatus.REJECTED, reason=reason)
        self._saved_cancels.forget(ref)

    def seconds_behind(self) -> float:
        """How long the oldest update that is not recorded yet has been waiting, at any Venue."""
        return max(map(self._venue_seconds_behind, self._adapters), default=0)

    def _venue_seconds_behind(self, venue: Venue) -> float:
        since = self._adapters[venue].waiting_since()
        return 0 if since is None else max(0, time.monotonic() - since)

    async def _follow(self, venue: Venue, adapter: VenueAdapter) -> None:
        while True:
            try:
                # Closed here because a loop that is canceled leaves its generator open.
                async with aclosing(adapter.updates()) as updates:
                    async for update in updates:
                        await _save_when_possible(update, partial(self._record, venue, update))
                logger.warning("The update stream of %s ended; reconnecting", venue)
            except Exception:
                logger.exception("The update stream of %s failed; reconnecting", venue)
                VENUE_STREAM_FAILURES.labels(venue.value).inc()
            await asyncio.sleep(RETRY_SECONDS)

    async def _record(self, venue: Venue, update: VenueUpdate) -> None:
        if isinstance(update, AcceptanceReported):
            await self._record_acceptance(venue, update.ref)
            return
        if isinstance(update, ResetReported):
            await self._record_reset(venue, update)
            return
        async with self._database.transaction(account_id=update.ref.account_id) as connection:
            order = await _lock_order(connection, update.ref)
            if order is None:
                logger.error("%s reported an unknown Order: %s", venue, update)
                return
            with span(
                f"record {type(update).__name__}",
                parent=order.traceparent,
                attributes={"meridian.order_id": str(order.id), "meridian.venue": venue.value},
            ):
                has_ended = True
                match update:
                    case FillReported():
                        has_ended = await _record_fill(connection, venue, order, update)
                    case CancelReported(reason=reason):
                        await _record_end(
                            connection, update.ref, order, OrderStatus.CANCELED, reason=reason
                        )
                    case ExpiryReported():
                        await _record_end(connection, update.ref, order, OrderStatus.EXPIRED)
        if has_ended:
            self._saved_cancels.forget(update.ref)

    async def _record_reset(self, venue: Venue, reset: ResetReported) -> None:
        account_id = reset.account_id
        async with self._database.transaction(account_id=account_id) as connection:
            open_orders = await _lock_open_orders(connection, account_id)
            if not await _is_current(connection, reset, open_orders.keys()):
                logger.warning(
                    "Account %s: moved on while its Venue reset was looked into; waiting for the "
                    "next report",
                    account_id,
                )
                return
            today = trading_day_of(datetime.now(UTC))
            for exposure in await lock_exposures(connection, account_id):
                wiped = exposure.after_venue_reset(today, self._marks)
                await save_exposure(connection, account_id, wiped)
            grant_id = await save_grant(connection, account_id, reset.balances)
            lost = [(ref, order) for ref, order in open_orders.items() if ref in reset.lost]
            for ref, order in lost:
                await _save(connection, ref, order, OrderStatus.CANCELED, reason=RESET_REASON)
            await record_venue_reset(connection, account_id, grant_id)
        for ref, _ in lost:
            self._saved_cancels.forget(ref)
        logger.warning(
            "Account %s: recorded a Venue reset of %s, which canceled %d open Orders",
            account_id,
            venue,
            len(lost),
        )

    async def _record_acceptance(self, venue: Venue, ref: VenueOrderRef) -> None:
        order = await self._save_send(ref, is_acknowledged=True)
        if (
            order is not None
            and not order.is_acknowledged
            and order.status is OrderStatus.PENDING_CANCEL
        ):
            # Not awaited, because a Venue that hangs would hold up its updates, and those would
            # hold up the submits to every Venue.
            self._run_in_background(self.cancel(venue, ref, order.symbol))


async def request_cancels(connection: Connection, account_id: UUID) -> list[OpenOrderRef]:
    """Save a cancel request for each open Order, which `OrderRouter.cancel` then passes on.

    Those whose cancel was requested before are returned as well, because that may have failed.
    """
    open_orders = await _lock_open_orders(connection, account_id)
    for order in open_orders.values():
        if order.status is OrderStatus.PENDING_CANCEL:
            continue
        check_transition(order.id, order.status, OrderStatus.PENDING_CANCEL)
        await connection.execute(
            "UPDATE orders SET status = %s, updated_at = now() WHERE id = %s AND account_id = %s",
            (OrderStatus.PENDING_CANCEL.value, order.id, account_id),
        )
        await record_order_change(connection, account_id, order.id)
    return [OpenOrderRef(ref, order.symbol) for ref, order in open_orders.items()]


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


async def _read_unacknowledged(connection: Connection, account_id: UUID) -> list[VenueOrder]:
    cursor = await connection.execute(
        f"""
        SELECT {VENUE_ORDER_COLUMNS} FROM orders
        WHERE account_id = %s AND acknowledged_at IS NULL
          AND status IN ('PENDING_SEND', 'PENDING_CANCEL')
        ORDER BY created_at, id
        """,
        (account_id,),
    )
    return [venue_order(account_id, row) for row in await cursor.fetchall()]


async def _read_canceling(connection: Connection, account_id: UUID) -> list[OpenOrderRef]:
    """The Orders at the Venue whose cancel was requested. Send recovery has the others."""
    cursor = await connection.execute(
        """
        SELECT venue_client_order_id, symbol FROM orders
        WHERE account_id = %s AND status = 'PENDING_CANCEL' AND acknowledged_at IS NOT NULL
        ORDER BY created_at, id
        """,
        (account_id,),
    )
    return [
        OpenOrderRef(VenueOrderRef(account_id, row["venue_client_order_id"]), Symbol(row["symbol"]))
        for row in await cursor.fetchall()
    ]


async def _lock_canceling(
    connection: Connection, account_id: UUID, orders: Collection[OpenOrderRef]
) -> set[str]:
    """Which of the Orders still have a cancel requested, by Venue client order ID.

    Locked, which waits for a request that is still being saved.
    """
    cursor = await connection.execute(
        """
        SELECT venue_client_order_id, status FROM orders
        WHERE account_id = %s AND venue_client_order_id = ANY(%s) ORDER BY created_at, id FOR UPDATE
        """,
        (account_id, [order.ref.venue_client_order_id for order in orders]),
    )
    return {
        row["venue_client_order_id"]
        for row in await cursor.fetchall()
        if row["status"] == OrderStatus.PENDING_CANCEL.value
    }


async def _is_too_old(connection: Connection, account_id: UUID, order_id: UUID) -> bool:
    """Whether recovery must not send the Order any more, by the database's clock."""
    cursor = await connection.execute(
        """
        SELECT 1 FROM orders WHERE id = %s AND account_id = %s AND type = %s
          AND clock_timestamp() - created_at >= make_interval(secs => %s)
        """,
        (order_id, account_id, OrderType.MARKET.value, MARKET_ORDER_MAX_AGE_SECONDS),
    )
    return await cursor.fetchone() is not None


_STATE_COLUMNS = """id, symbol, side, status, quantity, filled_quantity,
    acknowledged_at IS NOT NULL AS is_acknowledged, traceparent"""


async def _lock_open_orders(
    connection: Connection, account_id: UUID
) -> dict[VenueOrderRef, _OrderState]:
    cursor = await connection.execute(
        f"""
        SELECT venue_client_order_id, {_STATE_COLUMNS} FROM orders
        WHERE account_id = %s AND NOT status = ANY(%s) ORDER BY created_at, id FOR UPDATE
        """,
        (account_id, [status.value for status in FINAL_STATUSES]),
    )
    return {
        VenueOrderRef(account_id, row["venue_client_order_id"]): _order_state(row)
        for row in await cursor.fetchall()
    }


async def _is_current(
    connection: Connection, reset: ResetReported, open_orders: Collection[VenueOrderRef]
) -> bool:
    """Whether the Account is still as it was when the Venue was asked."""
    cursor = await connection.execute(
        """
        SELECT (SELECT id FROM venue_grants WHERE account_id = %(account_id)s
                ORDER BY granted_at DESC LIMIT 1) AS latest_grant,
               (SELECT count(*) FROM fills WHERE account_id = %(account_id)s) AS fill_count
        """,
        {"account_id": reset.account_id},
    )
    now = await cursor.fetchone()
    return (
        now is not None
        and now["latest_grant"] == reset.previous_grant
        and now["fill_count"] == reset.fill_count
        and reset.lost | reset.kept >= set(open_orders)
    )


async def _lock_order(connection: Connection, ref: VenueOrderRef) -> _OrderState | None:
    cursor = await connection.execute(
        f"""
        SELECT {_STATE_COLUMNS} FROM orders
        WHERE venue_client_order_id = %s AND account_id = %s FOR UPDATE
        """,
        (ref.venue_client_order_id, ref.account_id),
    )
    row = await cursor.fetchone()
    return None if row is None else _order_state(row)


def _order_state(row: DictRow) -> _OrderState:
    return _OrderState(
        id=row["id"],
        symbol=Symbol(row["symbol"]),
        side=Side(row["side"]),
        status=OrderStatus(row["status"]),
        quantity=row["quantity"],
        filled_quantity=row["filled_quantity"],
        is_acknowledged=row["is_acknowledged"],
        traceparent=row["traceparent"],
    )


async def _record_fill(
    connection: Connection, venue: Venue, order: _OrderState, fill: FillReported
) -> bool:
    """Record the fill unless it was before. True if it filled the Order."""
    inserted = await connection.execute(
        """
        INSERT INTO fills (order_id, account_id, venue, venue_fill_id, price, quantity, fee,
                           fee_asset, filled_at, is_maker)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (venue, venue_fill_id) DO NOTHING RETURNING id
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
            fill.is_maker,
        ),
    )
    new_fill = await inserted.fetchone()
    if new_fill is None:
        recorded = await connection.execute(
            "SELECT 1 FROM fills WHERE venue = %s AND venue_fill_id = %s AND order_id = %s",
            (venue.value, fill.venue_fill_id, order.id),
        )
        if await recorded.fetchone() is None:
            logger.error("Fill dropped, its ID belongs to another Order's fill: %s", fill)
        return False
    if order.filled_quantity + fill.quantity >= order.quantity:
        target = OrderStatus.FILLED
    elif order.status is OrderStatus.PENDING_CANCEL:
        target = OrderStatus.PENDING_CANCEL
    else:
        target = OrderStatus.PARTIALLY_FILLED
    await _save(connection, fill.ref, order, target, fill=fill)
    await record_new_fill(connection, fill.ref.account_id, new_fill["id"])
    return target is OrderStatus.FILLED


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


async def _mark_acknowledged(
    connection: Connection, ref: VenueOrderRef, order: _OrderState
) -> None:
    await connection.execute(
        "UPDATE orders SET acknowledged_at = now(), updated_at = now() "
        "WHERE id = %s AND account_id = %s",
        (order.id, ref.account_id),
    )
    await record_order_change(connection, ref.account_id, order.id)


async def _save(
    connection: Connection,
    ref: VenueOrderRef,
    order: _OrderState,
    status: OrderStatus,
    *,
    fill: FillReported | None = None,
    reason: str | None = None,
) -> None:
    """Move the Order on because of its Venue's answer, which also ends any recovery of its send."""
    check_transition(order.id, order.status, status)
    await _update_exposure(connection, ref.account_id, order, status, fill)
    await connection.execute(
        """
        UPDATE orders SET status = %s, filled_quantity = %s, reason = %s, updated_at = now(),
            acknowledged_at = coalesce(acknowledged_at, now())
        WHERE id = %s AND account_id = %s
        """,
        (
            status.value,
            order.filled_quantity if fill is None else order.filled_quantity + fill.quantity,
            reason,
            order.id,
            ref.account_id,
        ),
    )
    await record_order_change(connection, ref.account_id, order.id)


async def _update_exposure(
    connection: Connection,
    account_id: UUID,
    order: _OrderState,
    status: OrderStatus,
    fill: FillReported | None,
) -> None:
    if fill is None and status not in FINAL_STATUSES:
        return
    exposure = await lock_exposure(connection, account_id, order.symbol)
    if fill is not None:
        updated = exposure.with_fill(order.side, fill.price, fill.quantity, fill.filled_at)
    else:
        updated = exposure.with_opened(order.side, order.filled_quantity - order.quantity)
    await save_exposure(connection, account_id, updated)
