"""Follows the `ticks` topic: Mids for risk checks and ticks for `WS /v1/market` (ADR 0013).

Everything is kept in memory. A gateway that starts reads the end of the topic for the latest Mids,
and the ticks before 00:00 Singapore time for the ones the Trading day began with.
"""

import asyncio
import logging
import threading
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from confluent_kafka import Consumer, KafkaException, Message, TopicPartition
from pydantic import ValidationError

from meridian.bus import Tick, Topic, decode_tick
from meridian.gateway._exposure import start_of_trading_day, trading_day_of
from meridian.gateway.venue import Symbol

LOOK_BACK = 2000
"""How many ticks to read back for the last ones before some moment, over all symbols."""
MAX_WAITING_TICKS = 1000
"""How far a subscriber may fall behind, a minute or so, before it is cut off."""
RETRY_SECONDS = 1.0
START_SECONDS = 5.0
"""How long a gateway waits for the first Mids before it takes Orders without them."""
_POLL_SECONDS = 0.2
# Inside the 10 seconds Docker gives a stopping gateway.
_REQUEST_SECONDS = 5.0

logger = logging.getLogger(__name__)


class _CatchUpError(Exception):
    """The bus stopped answering, or the gateway is stopping."""


class FellBehindError(Exception):
    """The subscriber did not keep up, and has missed ticks."""


class TickSubscription:
    """The ticks of some symbols, from the moment it was made."""

    def __init__(self, symbols: Collection[Symbol]) -> None:
        self._symbols = frozenset(symbols)
        self._waiting: asyncio.Queue[Tick] = asyncio.Queue(MAX_WAITING_TICKS)
        self._has_missed_ticks = False

    def offer(self, symbol: Symbol, tick: Tick) -> None:
        if symbol not in self._symbols:
            return
        try:
            self._waiting.put_nowait(tick)
        except asyncio.QueueFull:
            self._has_missed_ticks = True

    async def next(self) -> Tick:
        if self._has_missed_ticks:
            raise FellBehindError
        return await self._waiting.get()


@dataclass(frozen=True, slots=True)
class _Mark:
    trading_day: date
    mid: Decimal


class TickFeed:
    """Implements `MarkSource`. Its Mids stay as they were while the bus or Simulator is away."""

    def __init__(self, bootstrap_servers: str) -> None:
        self._bootstrap_servers = bootstrap_servers
        self._latest_marks: dict[Symbol, _Mark] = {}
        self._opening_marks: dict[Symbol, _Mark] = {}
        self._latest_ticks: dict[Symbol, Tick] = {}
        self._subscriptions: defaultdict[UUID, set[TickSubscription]] = defaultdict(set)
        self._next_offsets: dict[int, int] = {}
        """Per partition, once it has been caught up with."""
        self._has_caught_up = asyncio.Event()

    # MarkSource

    def mid(self, symbol: Symbol) -> Decimal | None:
        mark = self._latest_marks.get(symbol)
        return None if mark is None else mark.mid

    def opening_mid(self, symbol: Symbol, trading_day: date) -> Decimal | None:
        opening = self._opening_marks.get(symbol)
        if opening is not None and opening.trading_day == trading_day:
            return opening.mid
        # Without a tick since 00:00, the latest Mid was also the one at 00:00.
        latest = self._latest_marks.get(symbol)
        return latest.mid if latest is not None and latest.trading_day < trading_day else None

    # Subscribers

    def subscription_count(self, owner_id: UUID) -> int:
        return len(self._subscriptions.get(owner_id, ()))

    @contextmanager
    def subscribe(self, owner_id: UUID, symbols: Collection[Symbol]) -> Iterator[TickSubscription]:
        """Get the symbols' ticks, starting with their top of the book as it is now."""
        subscription = TickSubscription(symbols)
        self._offer_books([subscription])
        self._subscriptions[owner_id].add(subscription)
        try:
            yield subscription
        finally:
            self._subscriptions[owner_id].discard(subscription)
            if not self._subscriptions[owner_id]:
                del self._subscriptions[owner_id]

    def _offer_books(self, subscriptions: Iterable[TickSubscription]) -> None:
        for symbol, tick in self._latest_ticks.items():
            book = tick.model_copy(update={"trades": ()})
            for subscription in subscriptions:
                subscription.offer(symbol, book)

    # The bus, on a thread of its own because its client blocks

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        stopping = threading.Event()
        thread = threading.Thread(
            target=self._follow,
            args=(asyncio.get_running_loop(), stopping),
            name="ticks",
            daemon=True,
        )
        thread.start()
        try:
            # An Order checked before would be marked at the last fill price, hiding a loss.
            try:
                async with asyncio.timeout(START_SECONDS):
                    await self._has_caught_up.wait()
            except TimeoutError:
                logger.warning("Starting without ticks, because the bus does not answer")
            yield
        finally:
            stopping.set()
            await asyncio.to_thread(thread.join)

    def _follow(self, loop: asyncio.AbstractEventLoop, stopping: threading.Event) -> None:
        while not stopping.is_set():
            try:
                self._follow_until_failure(loop, stopping)
            except (KafkaException, _CatchUpError) as error:
                logger.warning("Cannot follow the ticks on the bus; trying again: %s", error)
                stopping.wait(RETRY_SECONDS)
            except Exception:
                logger.exception("Lost the ticks on the bus; reconnecting")
                stopping.wait(RETRY_SECONDS)

    def _follow_until_failure(
        self, loop: asyncio.AbstractEventLoop, stopping: threading.Event
    ) -> None:
        consumer = Consumer(
            {
                "bootstrap.servers": self._bootstrap_servers,
                # Required, but unused: every gateway reads every partition and commits nothing.
                "group.id": "gateway-ticks",
                "enable.auto.commit": False,
                "auto.offset.reset": "latest",
            }
        )
        try:
            partitions = _partitions(consumer)
            missed: list[Tick] = []
            caught_up: dict[int, int] = {}
            for partition in partitions:
                if partition not in self._next_offsets:
                    ticks, caught_up[partition] = _catch_up(consumer, partition, stopping)
                    missed += ticks
            if caught_up:
                self._next_offsets.update(caught_up)
                loop.call_soon_threadsafe(self._start_from, missed)
            consumer.assign([_at(each, self._next_offsets[each]) for each in partitions])
            logger.info("Following the ticks on %s", self._bootstrap_servers)
            while not stopping.is_set():
                message = consumer.poll(_POLL_SECONDS)
                if message is None:
                    continue
                tick = _tick_in(message)
                source, offset = message.partition(), message.offset()
                if source is not None and offset is not None:
                    self._next_offsets[source] = offset + 1
                if tick is not None:
                    loop.call_soon_threadsafe(self._relay, tick)
        finally:
            consumer.close()

    def _start_from(self, missed: Iterable[Tick]) -> None:
        for tick in missed:
            self._record(tick)
        self._offer_books(self._all_subscriptions())
        self._has_caught_up.set()

    def _relay(self, tick: Tick) -> None:
        symbol = self._record(tick)
        for subscription in self._all_subscriptions():
            subscription.offer(symbol, tick)

    def _record(self, tick: Tick) -> Symbol:
        symbol = Symbol(tick.symbol)
        self._latest_ticks[symbol] = tick
        if tick.mid is not None:
            day = trading_day_of(tick.published_at)
            previous = self._latest_marks.get(symbol)
            if previous is not None and previous.trading_day < day:
                self._opening_marks[symbol] = _Mark(day, previous.mid)
            self._latest_marks[symbol] = _Mark(day, tick.mid)
        return symbol

    def _all_subscriptions(self) -> list[TickSubscription]:
        return [each for owned in self._subscriptions.values() for each in owned]


def _catch_up(
    consumer: Consumer, partition: int, stopping: threading.Event
) -> tuple[list[Tick], int]:
    """The last ticks before 00:00 and before now, and the offset to go on from."""
    midnight = start_of_trading_day(datetime.now(UTC))
    [found] = consumer.offsets_for_times(
        [_at(partition, int(midnight.timestamp() * 1000))], _REQUEST_SECONDS
    )
    if found.error is not None:
        raise KafkaException(found.error)
    low, high = consumer.get_watermark_offsets(_at(partition), _REQUEST_SECONDS)
    # Negative when every tick is from before 00:00.
    opening = found.offset if found.offset >= 0 else high
    ticks: list[Tick] = []
    for start, end in (
        (max(low, opening - LOOK_BACK), opening),
        (max(opening, high - LOOK_BACK), high),
    ):
        if start < end:
            consumer.assign([_at(partition, start)])
            found_ticks = (_tick_in(message) for message in _read_until(consumer, end, stopping))
            ticks += [tick for tick in found_ticks if tick is not None]
    return ticks, high


def _tick_in(message: Message) -> Tick | None:
    """None for what the gateway has no use for."""
    if error := message.error():
        raise KafkaException(error)
    try:
        tick = decode_tick(message.value() or b"")
    except ValidationError:
        logger.exception("Skipped a message that is not a tick, at offset %s", message.offset())
        return None
    # The Simulator can follow symbols that Accounts do not trade.
    return tick if tick.symbol in Symbol else None


def _at(partition: int, offset: int | None = None) -> TopicPartition:
    if offset is None:
        return TopicPartition(Topic.TICKS.value, partition)
    return TopicPartition(Topic.TICKS.value, partition, offset)


def _partitions(consumer: Consumer) -> list[int]:
    topic = consumer.list_topics(Topic.TICKS.value, _REQUEST_SECONDS).topics[Topic.TICKS.value]
    if topic.error is not None:
        raise KafkaException(topic.error)
    return sorted(topic.partitions)


def _read_until(consumer: Consumer, end: int, stopping: threading.Event) -> Iterator[Message]:
    """The messages of the one assigned partition up to but excluding the offset `end`."""
    deadline = time.monotonic() + _REQUEST_SECONDS
    while not stopping.is_set():
        message = consumer.poll(_POLL_SECONDS)
        if message is None:
            if time.monotonic() >= deadline:
                raise _CatchUpError("no tick came in time")
            continue
        offset = message.offset()
        if offset is not None and offset >= end:
            return
        yield message
        deadline = time.monotonic() + _REQUEST_SECONDS
        if offset == end - 1:
            return
    raise _CatchUpError("stopping")
