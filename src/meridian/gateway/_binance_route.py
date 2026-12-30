"""The Binance testnet as a Venue: every Account trades on the Venue account of its credentials."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from meridian.gateway._account_reader import AccountReader
from meridian.gateway._metrics import VENUE_STREAM_FAILURES
from meridian.gateway._reset_detection import find_reset
from meridian.gateway.binance_testnet import (
    RECEIVE_WINDOW_SECONDS,
    BinanceTestnet,
    CredentialsRefusedError,
    ExecutionReport,
    RequestRefusedError,
    Trade,
    VenueUnavailableError,
)
from meridian.gateway.venue import (
    AcceptanceReported,
    CancelReported,
    ExpiryReported,
    FillReported,
    Symbol,
    TimeInForce,
    UnknownOrderError,
    Venue,
    VenueCredentials,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
    VenueResetPendingError,
    VenueUpdate,
)
from meridian.ledger import VenueFill, VenueRecords

# How far ahead Binance lets a clock run, and how long it waits for its matching engine.
_CLOCK_TOLERANCE_SECONDS = 1
_ENGINE_TIMEOUT_SECONDS = 10
SETTLE_SECONDS = RECEIVE_WINDOW_SECONDS + _CLOCK_TOLERANCE_SECONDS + _ENGINE_TIMEOUT_SECONDS
"""A submit can still be placed this long after it was sent."""
SECOND_LOOK_SECONDS = 10.0
"""Binance's lookups lag behind its matching engine, so one made as a stream starts can miss what
happened just before."""
RESET_CHECK_SECONDS = 60.0
RECORDS_INTERVAL_SECONDS = 1.5
"""Between two readings of a trade history. All Accounts share the testnet's rate limit, and passing
it would also hold up their Orders and cancels."""
RECONNECT_SECONDS = 1.0
MAX_RECONNECT_SECONDS = 60.0

logger = logging.getLogger(__name__)


class _UpdateQueue:
    """The updates in the order they arrived, and since when the oldest has been waiting."""

    def __init__(self) -> None:
        self._waiting: deque[tuple[float, VenueUpdate]] = deque()
        self._has_any = asyncio.Event()

    def put_nowait(self, update: VenueUpdate) -> None:
        self._waiting.append((time.monotonic(), update))
        self._has_any.set()

    async def first(self) -> VenueUpdate:
        """The oldest, which stays until `drop_first`."""
        while not self._waiting:
            self._has_any.clear()
            await self._has_any.wait()
        return self._waiting[0][1]

    def drop_first(self) -> None:
        self._waiting.popleft()

    def waiting_since(self) -> float | None:
        # Not looked at first, because the metrics are read from another thread.
        try:
            return self._waiting[0][0]
        except IndexError:
            return None


@dataclass(frozen=True, slots=True)
class _Feed:
    """The running update stream, with one task per Account that it follows."""

    updates: _UpdateQueue
    tasks: dict[UUID, asyncio.Task[None]]


class BinanceRoute:
    def __init__(self, testnet: BinanceTestnet, accounts: AccountReader) -> None:
        self._testnet = testnet
        self._accounts = accounts
        self._started_at = time.monotonic()
        self._unsettled: dict[VenueOrderRef, float] = {}
        """When each submit whose outcome is unknown was sent."""
        self._feed: _Feed | None = None
        self._reading_records = asyncio.Lock()
        self._records_read_at = float("-inf")

    async def submit(self, order: VenueOrder) -> None:
        ref = order.ref
        credentials = await self._accounts.credentials(ref.account_id)
        self._follow(ref.account_id)
        self._unsettled[ref] = time.monotonic()
        try:
            await self._testnet.place_order(credentials, order)
        except RequestRefusedError as refusal:
            del self._unsettled[ref]
            raise VenueRejectedError(refusal.reason) from None
        del self._unsettled[ref]

    async def has_order(self, order: VenueOrder) -> bool:
        credentials = await self._accounts.credentials(order.ref.account_id)
        wait = self._settles_at(order.ref) - time.monotonic()
        if await self._is_placed(credentials, order):
            return True
        if wait > 0:
            await asyncio.sleep(wait)
            if await self._is_placed(credentials, order):
                return True
        # A Venue reset would have wiped the Order too, even one that was filled.
        if not await self._knows_oldest_order(order.ref.account_id):
            raise VenueUnavailableError("there may have been a Venue reset")
        return False

    async def cancel(self, ref: VenueOrderRef, symbol: Symbol) -> None:
        credentials = await self._accounts.credentials(ref.account_id)
        if not await self._testnet.cancel_order(credentials, symbol, ref.venue_client_order_id):
            raise UnknownOrderError(ref)

    async def updates(self) -> AsyncGenerator[VenueUpdate]:
        """Follow each Account from the first time it has an open Order.

        Whatever a stream missed is looked up when it starts, for the Orders that the gateway's
        database still has as open.
        """
        feed = _Feed(_UpdateQueue(), {})
        self._feed = feed
        reset_watch = asyncio.create_task(
            self._watch_for_resets(feed.updates), name="watch the testnet for Venue resets"
        )
        try:
            for account_id in await self._accounts.with_open_orders(Venue.BINANCE_TESTNET):
                self._follow(account_id)
            while True:
                yield await feed.updates.first()
                feed.updates.drop_first()
        finally:
            self._feed = None
            tasks = [reset_watch, *feed.tasks.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def waiting_since(self) -> float | None:
        feed = self._feed
        return None if feed is None else feed.updates.waiting_since()

    async def balances(self, account_id: UUID) -> dict[str, Decimal]:
        """Everything the Account holds at the testnet per Asset, free or locked."""
        return await self._testnet.balances(await self._accounts.credentials(account_id))

    async def trade_history(self, account_id: UUID, symbol: Symbol) -> dict[str, Trade]:
        """The testnet's record of the trades since its last Venue reset, by Venue fill ID."""
        credentials = await self._accounts.credentials(account_id)
        trades = await self._testnet.trades(credentials, symbol)
        return {_venue_fill_id(trade): trade for trade in trades}

    async def records(self, account_id: UUID) -> VenueRecords:
        async with self._reading_records:
            next_at = self._records_read_at + RECORDS_INTERVAL_SECONDS
            await asyncio.sleep(max(0, next_at - time.monotonic()))
            try:
                return await self._read_records(account_id)
            finally:
                self._records_read_at = time.monotonic()

    async def _read_records(self, account_id: UUID) -> VenueRecords:
        try:
            balances = await self.balances(account_id)
            histories = [await self.trade_history(account_id, symbol) for symbol in Symbol]
        except RequestRefusedError as refusal:
            raise VenueUnavailableError(refusal.reason) from None
        # Last, so that a reset before any of these shows.
        await self.check_for_reset(account_id)
        return VenueRecords(
            balances=balances,
            fills=[
                _venue_fill(venue_fill_id, trade)
                for history in histories
                for venue_fill_id, trade in history.items()
            ],
        )

    async def check_for_reset(self, account_id: UUID) -> None:
        try:
            is_known = await self._knows_oldest_order(account_id)
        except RequestRefusedError as refusal:
            raise VenueUnavailableError(refusal.reason) from None
        if not is_known:
            raise VenueResetPendingError

    async def _knows_oldest_order(self, account_id: UUID) -> bool:
        """False means a Venue reset, or a lookup that lags."""
        oldest = await self._accounts.oldest_placed_order(account_id)
        credentials = await self._accounts.credentials(account_id)
        return oldest is None or await self._is_placed(credentials, oldest)

    async def _watch_for_resets(self, updates: _UpdateQueue) -> None:
        """The testnet announces no reset, and an Account without open Orders has no stream."""
        while True:
            await asyncio.sleep(RESET_CHECK_SECONDS)
            try:
                accounts = await self._accounts.with_placed_orders(Venue.BINANCE_TESTNET)
                # One by one, because a reset hits every Account, and submits share the rate limit.
                for account_id in accounts:
                    await self._report_reset(account_id, updates)
            except Exception:
                logger.exception("Looking for Venue resets failed; will look again")

    async def _report_reset(self, account_id: UUID, updates: _UpdateQueue) -> None:
        try:
            reset = await find_reset(
                self._testnet, self._accounts, account_id, is_settled=self._is_settled
            )
        except (VenueUnavailableError, RequestRefusedError, CredentialsRefusedError) as error:
            logger.warning(
                "Account %s: could not look for a Venue reset (%s)", account_id, repr(error)
            )
        except Exception:
            logger.exception("Account %s: looking for a Venue reset failed", account_id)
        else:
            if reset is not None:
                updates.put_nowait(reset)

    def _settles_at(self, ref: VenueOrderRef) -> float:
        """When a submit that is not known to have arrived can no longer do so."""
        # A submit this gateway did not make was made before it started.
        return self._unsettled.get(ref, self._started_at) + SETTLE_SECONDS

    def _is_settled(self, ref: VenueOrderRef) -> bool:
        return time.monotonic() >= self._settles_at(ref)

    async def _is_placed(self, credentials: VenueCredentials, order: VenueOrder) -> bool:
        ref = order.ref
        found = await self._testnet.find_order(credentials, order.symbol, ref.venue_client_order_id)
        return found is not None

    def _follow(self, account_id: UUID) -> None:
        # Without a feed there is nothing to do: the next one starts with every open Order.
        if self._feed is not None and account_id not in self._feed.tasks:
            self._feed.tasks[account_id] = asyncio.create_task(
                self._follow_account(account_id, self._feed.updates),
                name=f"follow Account {account_id} at the testnet",
            )

    async def _follow_account(self, account_id: UUID, updates: _UpdateQueue) -> None:
        delay = RECONNECT_SECONDS
        while True:
            started_at = time.monotonic()
            try:
                await self._follow_stream(account_id, updates)
                logger.info("Account %s: its testnet stream ended; reconnecting", account_id)
            except (VenueUnavailableError, RequestRefusedError) as error:
                VENUE_STREAM_FAILURES.labels(Venue.BINANCE_TESTNET.value).inc()
                logger.warning(
                    "Account %s: its testnet stream failed (%s); reconnecting", account_id, error
                )
            except Exception:
                VENUE_STREAM_FAILURES.labels(Venue.BINANCE_TESTNET.value).inc()
                logger.exception("Account %s: following the testnet failed", account_id)
            if time.monotonic() - started_at > MAX_RECONNECT_SECONDS:
                delay = RECONNECT_SECONDS
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RECONNECT_SECONDS)

    async def _follow_stream(self, account_id: UUID, updates: _UpdateQueue) -> None:
        credentials = await self._accounts.credentials(account_id)
        async with self._testnet.execution_reports(credentials) as reports:
            # In this order, so that nothing falls between the two. What both report is recorded
            # once.
            await self._catch_up(account_id, credentials, updates)
            streamed: dict[str, Decimal] = {}  # The quantity filled on this stream, per order.
            second_look = asyncio.create_task(self._look_again(account_id, credentials, updates))
            try:
                async for report in reports:
                    is_missing_fills = _count(streamed, report)
                    for update in await self._reported_updates(
                        account_id, credentials, report, is_missing_fills=is_missing_fills
                    ):
                        updates.put_nowait(update)
            finally:
                second_look.cancel()

    async def _look_again(
        self, account_id: UUID, credentials: VenueCredentials, updates: _UpdateQueue
    ) -> None:
        while True:
            await asyncio.sleep(SECOND_LOOK_SECONDS)
            try:
                await self._catch_up(account_id, credentials, updates)
            except Exception:
                logger.exception("Account %s: its second look failed; repeating it", account_id)
            else:
                return

    async def _catch_up(
        self, account_id: UUID, credentials: VenueCredentials, updates: _UpdateQueue
    ) -> None:
        """Report where each of the Account's open Orders is now, with every fill it has had."""
        for order in await self._accounts.open_orders(account_id):
            ref = order.ref
            found = await self._testnet.find_order(
                credentials, order.symbol, ref.venue_client_order_id
            )
            if found is None:
                # Send recovery deals with an Order that was never placed.
                logger.info("Order %s: the testnet does not have it", ref)
                continue
            missed: list[VenueUpdate] = [AcceptanceReported(ref)]
            if found.executed_quantity:
                missed += await self._fills(
                    credentials, ref, order.symbol, found.order_id, found.executed_quantity
                )
            is_immediate = order.time_in_force is TimeInForce.IOC
            missed += _end(ref, found.status, found.expiry_reason, is_immediate=is_immediate)
            for update in missed:
                updates.put_nowait(update)

    async def _reported_updates(
        self,
        account_id: UUID,
        credentials: VenueCredentials,
        report: ExecutionReport,
        *,
        is_missing_fills: bool,
    ) -> list[VenueUpdate]:
        ref = VenueOrderRef(account_id, report.canceled_client_order_id or report.client_order_id)
        if report.execution_type == "NEW":
            return [AcceptanceReported(ref)]
        trade = report.trade()
        end = _end(ref, report.status, report.expiry_reason, is_immediate=report.is_immediate)
        if is_missing_fills and (end or report.status == "FILLED"):
            # The last chance for a fill that was missed: a final Order is never looked up again.
            fills = await self._fills(
                credentials, ref, report.symbol, report.order_id, report.cumulative_quantity
            )
            return [*fills, *end]
        return [*([_fill(ref, trade)] if trade else []), *end]

    async def _fills(
        self,
        credentials: VenueCredentials,
        ref: VenueOrderRef,
        symbol: str,
        order_id: int,
        filled_quantity: Decimal,
    ) -> list[VenueUpdate]:
        trades = await self._testnet.trades(credentials, symbol, order_id=order_id)
        if sum(trade.quantity for trade in trades) < filled_quantity:
            raise VenueUnavailableError("trades are missing from the trade history")
        return [_fill(ref, trade) for trade in trades]


def _count(streamed: dict[str, Decimal], report: ExecutionReport) -> bool:
    """Add the report's fill to its order's, and say whether the stream lacks any before it."""
    key = f"{report.symbol}-{report.order_id}"
    fill = report.quantity if report.execution_type == "TRADE" else Decimal(0)
    streamed[key] = streamed.get(key, Decimal(0)) + fill
    return streamed[key] < report.cumulative_quantity


def _fill(ref: VenueOrderRef, trade: Trade) -> FillReported:
    return FillReported(
        ref=ref,
        venue_fill_id=_venue_fill_id(trade),
        price=trade.price,
        quantity=trade.quantity,
        fee=trade.fee,
        fee_asset=trade.fee_asset,
        filled_at=trade.traded_at,
        is_maker=trade.is_maker,
    )


def _venue_fill(venue_fill_id: str, trade: Trade) -> VenueFill:
    return VenueFill(
        venue_fill_id=venue_fill_id,
        symbol=Symbol(trade.symbol).value,
        side="BUY" if trade.is_buyer else "SELL",
        price=trade.price,
        quantity=trade.quantity,
        fee=trade.fee,
        fee_asset=trade.fee_asset,
        filled_at=trade.traded_at,
    )


def _venue_fill_id(trade: Trade) -> str:
    """A trade ID is shared by both sides and other symbols, and may return after a Venue reset.

    The order ID tells those apart, short of both returning together.
    """
    return f"{trade.symbol}-{trade.order_id}-{trade.id}"


def _end(
    ref: VenueOrderRef, status: str, expiry_reason: str | None, *, is_immediate: bool
) -> list[VenueUpdate]:
    match status:
        case "CANCELED":
            return [CancelReported(ref)]
        case "EXPIRED" | "EXPIRED_IN_MATCH" if is_immediate:
            return [ExpiryReported(ref)]
        case "EXPIRED" | "EXPIRED_IN_MATCH":
            # Expired is for IOC remainders. This is the Venue ending a resting Order.
            return [CancelReported(ref, f"ended by the Venue: {expiry_reason or status}")]
    return []
