"""The ticks a live Simulator puts on the bus."""

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from confluent_kafka import KafkaError, Producer
from fake_binance import depth_update, trade
from message_bus import mock_bus
from simulator_session import ALICE, fills, limit, running
from tick_bus import reading_ticks

from meridian.bus import TickTrade
from meridian.gateway.venue import Side
from meridian.simulator.core import Simulator
from meridian.simulator.service import SimulatorConfig
from meridian.simulator.ticks import Ticker, _publish


@pytest.fixture
def bus() -> Iterator[str]:
    """Each test reads its topic from the start, so none may share it."""
    with mock_bus() as address:
        yield address


def run(scenario: Callable[[], Coroutine[None, None, None]]) -> None:
    asyncio.run(scenario())


def test_ticks_carry_the_top_of_the_book_the_mid_and_the_trades(tmp_path: Path, bus: str) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape", bus=bus) as session:
            with reading_ticks(bus) as ticks:
                top = (await asyncio.to_thread(ticks.until_mid, "100.5"))[-1]
                assert top.bid is not None
                assert top.ask is not None
                assert (top.bid.price, top.bid.quantity) == (Decimal(100), Decimal(1))
                assert (top.ask.price, top.ask.quantity) == (Decimal(101), Decimal(2))

                session.binance.send(
                    trade("BTCUSDT", 1, price="100.5", size="0.25"),
                    trade("BTCUSDT", 2, price="101", size="0.5", is_sell=False),
                    trade("ETHUSDT", 1, price="7", size="1"),
                )
                traded: list[TickTrade] = []
                while len(traded) < 2:
                    tick = await asyncio.to_thread(ticks.next)
                    assert tick is not None
                    assert tick.mid == Decimal("100.5")
                    traded += tick.trades
                assert [(each.side, each.price, each.quantity) for each in traded] == [
                    ("SELL", Decimal("100.5"), Decimal("0.25")),
                    ("BUY", Decimal(101), Decimal("0.5")),
                ]
                assert traded[0].traded_at.timestamp() == 1_700_000_000

    run(scenario)


def test_ticks_come_only_for_changes_and_no_faster_than_the_interval(
    tmp_path: Path, bus: str
) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape", bus=bus) as session:
            with reading_ticks(bus) as ticks:
                await asyncio.to_thread(ticks.until_mid, "100.5")
                # Below the best bid, so nothing a tick carries changes.
                session.binance.send(depth_update("BTCUSDT", 102, 102, bids=[("98", "5")]))
                assert await asyncio.to_thread(ticks.next, within=0.5) is None

                session.binance.send(
                    *(
                        depth_update("BTCUSDT", last, last, bids=[("100", str(last))])
                        for last in range(103, 153)
                    ),
                    depth_update("BTCUSDT", 153, 153, bids=[("100.8", "1")]),
                )
                burst = await asyncio.to_thread(ticks.until_mid, "100.9")
                # They arrive within milliseconds, so at most one interval ends in between.
                assert len(burst) <= 2

    run(scenario)


def test_ticks_have_no_prices_while_the_book_is_not_current(tmp_path: Path, bus: str) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape", bus=bus) as session:
            with reading_ticks(bus) as ticks:
                await asyncio.to_thread(ticks.until_mid, "100.5")
                session.binance.streams_requested.clear()
                session.binance.disconnect()
                lost = (await asyncio.to_thread(ticks.until_mid, None))[-1]
                assert (lost.bid, lost.ask) == (None, None)

                while not session.binance.streams_requested:
                    await asyncio.sleep(0.01)
                session.binance.send(depth_update("BTCUSDT", 102, 102, bids=[("100.2", "1")]))
                await asyncio.to_thread(ticks.until_mid, "100.6")

    run(scenario)


def test_restarted_simulator_does_not_publish_the_book_it_replayed(
    tmp_path: Path, bus: str
) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape", bus=bus):
            with reading_ticks(bus) as ticks:
                await asyncio.to_thread(ticks.until_mid, "100.5")
        async with running(tmp_path / "tape", bus=bus, is_synced=False):
            with reading_ticks(bus) as ticks:
                await asyncio.to_thread(ticks.until_mid, "100.5")
                after_restart = await asyncio.to_thread(ticks.next)
                assert after_restart is not None
                assert after_restart.mid is None

    run(scenario)


def test_simulator_trades_on_while_the_bus_is_away(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running(tmp_path / "tape", bus="127.0.0.1:1") as session:
            await session.venue.submit(limit(ALICE, "buy", Side.BUY, "101"))
            [fill] = await fills(session.venue, 1)
            assert fill.price == 101

    run(scenario)


def test_bus_address_comes_from_the_environment(tmp_path: Path) -> None:
    env = {"MERIDIAN_TAPE_DIR": str(tmp_path)}

    assert SimulatorConfig.from_env(env).kafka_bootstrap_servers is None
    with_bus = SimulatorConfig.from_env({**env, "MERIDIAN_KAFKA_BOOTSTRAP_SERVERS": "bus:9092"})
    assert with_bus.kafka_bootstrap_servers == "bus:9092"


def test_top_of_a_lost_tick_is_stated_again() -> None:
    simulator = Mock(spec=Simulator)
    simulator.top_of_book.return_value = None
    simulator.take_trades.return_value = []
    producer = Mock(spec=Producer)
    ticker = Ticker(simulator, ["BTCUSDT"])

    [lost] = ticker.take(datetime.now(UTC))
    _publish(producer, ticker, lost)
    assert ticker.take(datetime.now(UTC)) == []
    producer.produce.call_args.kwargs["on_delivery"](KafkaError(KafkaError.UNKNOWN), Mock())

    [again] = ticker.take(datetime.now(UTC))
    assert (again.bid, again.ask) == (lost.bid, lost.ask)
