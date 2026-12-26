"""Publishes the market the Simulator matches against to the bus, for marking positions and Bots.

Ticks go straight to the bus, not through an outbox (ADR 0013). Nothing here may hold up or stop
the Simulator: while the bus is away, ticks are dropped.
"""

import asyncio
import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from confluent_kafka import KafkaError, KafkaException, Message, Producer

from meridian.bus import Tick, TickLevel, TickTrade, Topic, encode_tick, mid_of
from meridian.engine import PriceLevel
from meridian.marketdata import Trade
from meridian.simulator.core import Simulator, from_units

INTERVAL_SECONDS = 0.1
"""The most often a symbol gets a tick, which is as often as Binance updates its book."""
# A tick that took longer says nothing about the market now.
_DELIVERY_TIMEOUT_MS = 5000
_FLUSH_SECONDS = 1
_EPOCH = datetime.fromtimestamp(0, UTC)

logger = logging.getLogger(__name__)

type _Top = tuple[TickLevel | None, TickLevel | None]


class Ticker:
    """Makes a tick for each symbol whose top of book changed or that traded."""

    def __init__(self, simulator: Simulator, symbols: Collection[str]) -> None:
        self._simulator = simulator
        self._symbols = tuple(symbols)
        self._last_tops: dict[str, _Top] = {}

    def take(self, now: datetime) -> list[Tick]:
        """What changed since the last call."""
        trades = self._simulator.take_trades()
        ticks = []
        for symbol in self._symbols:
            top = self._top(symbol)
            traded = tuple(_tick_trade(trade) for trade in trades if trade.symbol == symbol)
            if not traded and top == self._last_tops.get(symbol):
                continue
            self._last_tops[symbol] = top
            bid, ask = top
            ticks.append(
                Tick(
                    symbol=symbol,
                    published_at=now,
                    bid=bid,
                    ask=ask,
                    mid=mid_of(bid, ask),
                    trades=traded,
                )
            )
        return ticks

    def repeat(self, symbol: str) -> None:
        """Make a tick of the symbol next time even if nothing changes, because one was lost."""
        self._last_tops.pop(symbol, None)

    def _top(self, symbol: str) -> _Top:
        top = self._simulator.top_of_book(symbol)
        return (None, None) if top is None else (_tick_level(top.bid), _tick_level(top.ask))


async def publish_ticks(
    simulator: Simulator, symbols: Collection[str], bootstrap_servers: str
) -> None:
    """Publish until cancelled, waiting out outages of the bus."""
    ticker = Ticker(simulator, symbols)
    producer = Producer(
        {
            "bootstrap.servers": bootstrap_servers,
            # Keeps a symbol's ticks in order when some are sent again. Idempotence would too, but
            # it can fail for good, and ticks would then stop.
            "max.in.flight.requests.per.connection": 1,
            "message.timeout.ms": _DELIVERY_TIMEOUT_MS,
            "compression.type": "lz4",
        }
    )
    try:
        while True:
            for tick in ticker.take(datetime.now(UTC)):
                _publish(producer, ticker, tick)
            producer.poll(0)
            await asyncio.sleep(INTERVAL_SECONDS)
    finally:
        producer.flush(_FLUSH_SECONDS)
        producer.purge()
        producer.close()


def _publish(producer: Producer, ticker: Ticker, tick: Tick) -> None:
    def on_delivery(error: KafkaError | None, _: Message) -> None:
        if error is not None:
            logger.warning("A tick of %s was lost: %s", tick.symbol, error)
            ticker.repeat(tick.symbol)

    try:
        producer.produce(
            Topic.TICKS.value,
            key=tick.symbol,
            value=encode_tick(tick),
            timestamp=(tick.published_at - _EPOCH) // timedelta(milliseconds=1),
            on_delivery=on_delivery,
        )
    except (BufferError, KafkaException) as error:
        logger.warning("A tick of %s was not sent: %s", tick.symbol, error)
        ticker.repeat(tick.symbol)


def _tick_level(level: PriceLevel | None) -> TickLevel | None:
    if level is None:
        return None
    return TickLevel(price=from_units(level.price), quantity=from_units(level.size))


def _tick_trade(trade: Trade) -> TickTrade:
    return TickTrade(
        side=trade.side.value,
        price=trade.price,
        quantity=trade.size,
        traded_at=_EPOCH + timedelta(microseconds=trade.exchange_ts_ns // 1000),
    )
