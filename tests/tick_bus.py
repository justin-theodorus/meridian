"""Putting ticks on a bus, and reading what is there."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

from confluent_kafka import OFFSET_BEGINNING, Consumer, Producer, TopicPartition

from meridian.bus import Tick, TickLevel, TickTrade, Topic, decode_tick, encode_tick, mid_of

TIMEOUT_SECONDS = 15


def tick(symbol: str, bid: str, ask: str, *trades: TickTrade, published_at: datetime) -> Tick:
    best_bid = TickLevel(price=Decimal(bid), quantity=Decimal(1))
    best_ask = TickLevel(price=Decimal(ask), quantity=Decimal(2))
    return Tick(
        symbol=symbol,
        published_at=published_at,
        bid=best_bid,
        ask=best_ask,
        mid=mid_of(best_bid, best_ask),
        trades=trades,
    )


def send(bus: str, *ticks: Tick | bytes) -> None:
    """Return once the bus has them, in this order. Bytes go out as they are."""
    producer = Producer({"bootstrap.servers": bus, "max.in.flight": 1})
    for each in ticks:
        if isinstance(each, bytes):
            producer.produce(Topic.TICKS.value, key="BTCUSDT", value=each)
        else:
            producer.produce(
                Topic.TICKS.value,
                key=each.symbol,
                value=encode_tick(each),
                timestamp=int(each.published_at.timestamp() * 1000),
            )
        # One at a time, so that no two are in one batch and each keeps its own timestamp.
        assert producer.flush(TIMEOUT_SECONDS) == 0
    producer.close()


class TickReader:
    """Reads every tick from the first one on."""

    def __init__(self, consumer: Consumer) -> None:
        self._consumer = consumer

    def next(self, symbol: str = "BTCUSDT", *, within: float = TIMEOUT_SECONDS) -> Tick | None:
        """The symbol's next tick, by the key it has on the bus, or None if none comes."""
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            message = self._consumer.poll(0.05)
            if message is None:
                continue
            assert message.error() is None, message.error()
            found = decode_tick(message.value() or b"")
            assert message.key() == found.symbol.encode()
            if found.symbol == symbol:
                return found
        return None

    def until_mid(self, mid: str | None, symbol: str = "BTCUSDT") -> list[Tick]:
        """Every tick up to and including the next one with this Mid."""
        found: list[Tick] = []
        while not found or found[-1].mid != (None if mid is None else Decimal(mid)):
            following = self.next(symbol)
            assert following is not None, f"no tick with the Mid {mid} came after {found}"
            found.append(following)
        return found


@contextmanager
def reading_ticks(bus: str) -> Iterator[TickReader]:
    """The topic must exist."""
    consumer = Consumer({"bootstrap.servers": bus, "group.id": "test", "enable.auto.commit": False})
    try:
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while (topic := consumer.list_topics("ticks", 5).topics["ticks"]).error is not None:
            assert time.monotonic() < deadline, topic.error
            time.sleep(0.02)
        consumer.assign(
            [TopicPartition("ticks", each, OFFSET_BEGINNING) for each in topic.partitions]
        )
        yield TickReader(consumer)
    finally:
        consumer.close()
