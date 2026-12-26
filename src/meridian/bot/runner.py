"""Runs a strategy live. What it sees and what `submit` answers follow `run_backtest`.

The sockets live on the event loop and the strategy on a thread of its own, one callback at a
time, because `Trading.submit` returns its answer to the strategy directly.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from meridian.backtest import Strategy
from meridian.backtest.runner import MAX_BOOK_AGE_NS
from meridian.bot._messages import (
    Fill,
    FillMessage,
    Order,
    OrderMessage,
    SnapshotMessage,
    TickMessage,
)
from meridian.bot.gateway import GatewayClient
from meridian.engine import FillId, OrderFilled, Side, SubmitOrder, TopOfBookChanged

OUTCOME_TIMEOUT_SECONDS = 15.0
"""How long a submit waits to hear whether the Venue took the Order. The gateway gives the Venue 10
seconds to answer."""
MAX_BACKLOG = 10_000
"""Received messages the strategy has not handled yet, some minutes' worth."""
_NS_PER_SECOND = 10**9

logger = logging.getLogger(__name__)


class FellBehindError(Exception):
    """The strategy is too slow for the market it subscribed to."""


async def run_bot(
    strategy: Strategy,
    symbols: Collection[str],
    *,
    gateway_url: str,
    account_id: UUID,
    api_key: str,
) -> None:
    """Trade for the Account until cancelled, or until the strategy or the gateway fails.

    The strategy gets the event types a Backtest gives it. The differences are:

    - Ticks come at most every 100 ms: the trades since the last one, then the top of the book if
      it changed. What happened to the book in between is not seen.
    - Fills and ticks travel separately, so a fill can come before or after the trade that caused
      it. Order and fill IDs are numbered by the Bot, as a Backtest numbers its own.
    - While the strategy is behind, timers that were missed are called once.

    `submit` returns once the Venue has taken the Order. It returns None if anything refused it,
    and does so by itself in the case where `run_backtest` does: while the last tick the strategy
    was given has no book, or the top of the book last changed more than `MAX_BOOK_AGE_NS` ago.
    That is measured from when the Simulator published it, so this machine's clock must be right.

    A submit the gateway does not answer is repeated with its Idempotency key for a minute. Then
    `SubmitUnansweredError` ends the Bot, because the strategy cannot be told what it holds.

    The strategy is not told when its open Order ends unfilled, as after a Kill switch; that is
    logged. A Bot leaves its open Orders in place when it stops, and one that starts knows nothing
    of earlier runs, so pass a fresh strategy.
    """
    if strategy.timer_interval_ns is not None and strategy.timer_interval_ns <= 0:
        raise ValueError("timer_interval_ns must be positive")
    if not symbols:
        raise ValueError("a Bot needs at least one symbol")
    async with GatewayClient(gateway_url, account_id, api_key) as gateway:
        await _Bot(strategy, frozenset(symbols), gateway).run()


@dataclass(frozen=True, slots=True)
class _Received:
    at_ns: int
    message: TickMessage | OrderMessage | FillMessage


@dataclass(frozen=True, slots=True)
class _Book:
    """What the strategy was last told of a symbol."""

    top: TopOfBookChanged | None
    is_synced: bool
    changed_ns: int


@dataclass(frozen=True, slots=True)
class _OwnOrder:
    id: int
    remaining: int
    venue_fill_ids: frozenset[str] = frozenset()


class _Bot:
    """One run. It is also the `Trading` its strategy is given."""

    def __init__(self, strategy: Strategy, symbols: frozenset[str], gateway: GatewayClient) -> None:
        self._strategy = strategy
        self._symbols = symbols
        self._gateway = gateway

        # Used on the event loop only.
        self._received: asyncio.Queue[_Received] = asyncio.Queue()
        self._is_account_followed = asyncio.Event()
        self._outcomes: dict[UUID, Order] | None = None
        """Orders whose Venue has answered since the submit in progress began, if one is."""
        self._has_outcome = asyncio.Event()
        self._placing: asyncio.Task[None] | None = None
        self._is_stopping = False

        # Used on the strategy's thread only.
        self._now_ns = 0
        self._books: dict[str, _Book] = {}
        self._orders: dict[UUID, _OwnOrder] = {}
        self._last_id = 0

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="strategy")
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._follow_account())
                tasks.create_task(self._follow_market())
                tasks.create_task(self._run_strategy_until_stopped(thread))
        except ExceptionGroup as failures:
            # The first one cancelled the others, but two can fail at the same time.
            for other in failures.exceptions[1:]:
                logger.error("The Bot also failed with this", exc_info=other)
            raise failures.exceptions[0] from None
        finally:
            # Not on the event loop, which a submit in progress needs to end.
            await asyncio.to_thread(thread.shutdown)

    # On the event loop: what comes in

    async def _follow_market(self) -> None:
        # The strategy may trade from its first tick on, so its fills must be coming in by then.
        await self._is_account_followed.wait()
        async for tick in self._gateway.ticks(sorted(self._symbols)):
            self._receive(tick)

    async def _follow_account(self) -> None:
        async for message in self._gateway.account_changes():
            match message:
                case SnapshotMessage():
                    if message.orders and not self._is_account_followed.is_set():
                        logger.warning(
                            "The Account already has %d open Orders, which the strategy is not "
                            "told about",
                            len(message.orders),
                        )
                    for fill in message.fills:
                        self._receive(FillMessage(cursor=message.cursor, fill=fill))
                    for order in message.orders:
                        self._note_outcome(order)
                    self._is_account_followed.set()
                case OrderMessage():
                    self._note_outcome(message.order)
                    self._receive(message)
                case FillMessage():
                    self._receive(message)

    def _receive(self, message: TickMessage | OrderMessage | FillMessage) -> None:
        if self._received.qsize() >= MAX_BACKLOG:
            raise FellBehindError(f"the strategy has {MAX_BACKLOG} messages left to handle")
        self._received.put_nowait(_Received(time.time_ns(), message))

    def _note_outcome(self, order: Order) -> None:
        if self._outcomes is not None and not order.is_undecided:
            self._outcomes[order.id] = order
            self._has_outcome.set()

    # On the event loop: when the strategy is called

    async def _run_strategy_until_stopped(self, thread: ThreadPoolExecutor) -> None:
        try:
            await self._run_strategy(thread)
        finally:
            # At once, while the streams are still closing, so that no further submit starts.
            self._is_stopping = True
            if self._placing is not None:
                self._placing.cancel()

    async def _run_strategy(self, thread: ThreadPoolExecutor) -> None:
        async def call[**P](callback: Callable[P, None], *args: P.args, **_: P.kwargs) -> None:
            await self._loop.run_in_executor(thread, callback, *args)

        interval_ns = self._strategy.timer_interval_ns
        timer_ns: int | None = None
        received: _Received | None = None
        while True:
            if received is None:
                received = await self._next_received(timer_ns)
            if timer_ns is not None and (received is None or received.at_ns >= timer_ns):
                await call(self._call_timer, timer_ns)
                timer_ns = _next_deadline(timer_ns, interval_ns or 0, time.time_ns())
            elif received is not None:
                await call(self._deliver, received)
                if timer_ns is None and interval_ns and isinstance(received.message, TickMessage):
                    timer_ns = received.at_ns + interval_ns
                received = None

    async def _next_received(self, deadline_ns: int | None) -> _Received | None:
        """The next message, or None once the deadline has passed without one."""
        if deadline_ns is None:
            return await self._received.get()
        try:
            async with asyncio.timeout(max(0, deadline_ns - time.time_ns()) / _NS_PER_SECOND):
                return await self._received.get()
        except TimeoutError:
            return None

    # On the event loop: a submit

    async def _place(self, order: SubmitOrder) -> UUID | None:
        """Return the ID of the Order once it is known to be open, or None if it was refused."""
        if self._is_stopping:
            raise asyncio.CancelledError
        self._placing = asyncio.current_task()
        self._outcomes = {}
        try:
            order_id = await self._gateway.submit(order, idempotency_key=str(uuid4()))
            if order_id is None:
                return None
            outcome = await self._outcome(order_id)
        finally:
            self._outcomes = None
            self._placing = None
        if outcome is not None and outcome.has_ended_early and not outcome.filled_quantity:
            logger.warning("Order %s ended %s: %s", order_id, outcome.status, outcome.reason)
            return None
        return order_id

    async def _outcome(self, order_id: UUID) -> Order | None:
        """The Order once its Venue has answered, or None if that takes too long."""
        try:
            async with asyncio.timeout(OUTCOME_TIMEOUT_SECONDS):
                while self._outcomes is not None and order_id not in self._outcomes:
                    self._has_outcome.clear()
                    await self._has_outcome.wait()
        except TimeoutError:
            # It may still reach the Venue, so the strategy has to count it as open.
            logger.warning("Order %s has no answer from its Venue yet", order_id)
            return None
        return None if self._outcomes is None else self._outcomes[order_id]

    # On the strategy's thread

    @property
    def now_ns(self) -> int:
        return self._now_ns

    def submit(self, *, symbol: str, side: Side, price: int, quantity: int) -> int | None:
        if symbol not in self._symbols:
            raise ValueError(f"the Bot does not follow {symbol}")
        if price <= 0 or quantity <= 0:
            raise ValueError("price and quantity must be positive")
        if (problem := self._book_problem(symbol)) is not None:
            logger.warning("An order for %s was refused: %s", symbol, problem)
            return None
        order = SubmitOrder(symbol=symbol, side=side, price=price, quantity=quantity)
        placed = asyncio.run_coroutine_threadsafe(self._place(order), self._loop).result()
        if placed is None:
            return None
        own = _OwnOrder(id=self._new_id(), remaining=quantity)
        self._orders[placed] = own
        logger.info("Order %d is %s at the gateway", own.id, placed)
        return own.id

    def _book_problem(self, symbol: str) -> str | None:
        book = self._books.get(symbol)
        if book is None or not book.is_synced:
            return "there is no current book"
        age_ns = time.time_ns() - book.changed_ns
        if age_ns > MAX_BOOK_AGE_NS:
            return f"the top of the book last changed {age_ns / _NS_PER_SECOND:.1f} s ago"
        return None

    def _call_timer(self, deadline_ns: int) -> None:
        self._now_ns = max(self._now_ns, deadline_ns)
        self._strategy.on_timer(self)

    def _deliver(self, received: _Received) -> None:
        self._now_ns = max(self._now_ns, received.at_ns)
        match received.message:
            case TickMessage() as tick:
                self._deliver_tick(tick, received.at_ns)
            case FillMessage(fill=fill):
                self._deliver_fill(fill)
            case OrderMessage(order=order):
                if order.id in self._orders and order.has_ended_early:
                    logger.warning(
                        "Order %d ended %s (%s) with a part unfilled, which the strategy is not "
                        "told",
                        self._orders[order.id].id,
                        order.status,
                        order.reason,
                    )

    def _deliver_tick(self, tick: TickMessage, received_ns: int) -> None:
        previous = self._books.get(tick.symbol)
        last_top = None if previous is None else previous.top
        top = tick.top_of_book()
        # Trades alone do not show that the book still moves.
        is_repeat = previous is not None and previous.is_synced and top == last_top
        self._books[tick.symbol] = _Book(
            # A book that went out of sync is not an event in a Backtest either.
            top=last_top if top is None else top,
            is_synced=top is not None,
            changed_ns=previous.changed_ns
            if previous is not None and is_repeat
            # The earlier one, so that a Simulator whose clock is ahead cannot hide an old tick.
            else min(tick.published_ns, received_ns),
        )
        subscription = self._strategy.subscription
        if subscription.trades:
            for trade in tick.trade_events():
                self._strategy.on_tick(trade, self)
        if subscription.top_of_book and top is not None and top != last_top:
            self._strategy.on_tick(top, self)

    def _deliver_fill(self, fill: Fill) -> None:
        order = self._orders.get(fill.order_id)
        # Someone else's Order, or a fill that a snapshot repeats.
        if order is None or fill.venue_fill_id in order.venue_fill_ids:
            return
        remaining = order.remaining - fill.quantity
        if remaining > 0:
            self._orders[fill.order_id] = replace(
                order,
                remaining=remaining,
                venue_fill_ids=order.venue_fill_ids | {fill.venue_fill_id},
            )
        else:
            del self._orders[fill.order_id]
        self._strategy.on_fill(
            OrderFilled(
                fill_id=FillId(self._new_id(), 0),
                order_id=order.id,
                symbol=fill.symbol,
                side=Side[fill.side],
                price=fill.price,
                quantity=fill.quantity,
                remaining=remaining,
                fee=fill.quote_fee,
            ),
            self,
        )

    def _new_id(self) -> int:
        self._last_id += 1
        return self._last_id


def _next_deadline(deadline_ns: int, interval_ns: int, now_ns: int) -> int:
    """The first one after both the last deadline and now."""
    return deadline_ns + interval_ns * (max(0, now_ns - deadline_ns) // interval_ns + 1)
