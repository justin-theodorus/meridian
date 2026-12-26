"""The recorder's sockets, against a fake Binance on localhost."""

import asyncio
import signal
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from fake_binance import SYMBOLS, FakeBinance

from meridian.marketdata import (
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketRecord,
    RawMessage,
    Trade,
    decode_market_record,
)
from meridian.recorder import RecorderConfig, record
from meridian.recorder._backoff import Backoff
from meridian.tape import read_tape

TIMEOUT_SECONDS = 20


def config_for(venue: FakeBinance, tape: Path) -> RecorderConfig:
    return RecorderConfig(
        tape_directory=tape,
        stream_url=f"ws://127.0.0.1:{venue.port}",
        rest_url=f"http://127.0.0.1:{venue.port}",
        initial_backoff_seconds=0.1,
        max_backoff_seconds=0.2,
    )


def records(tape: Path, symbol: str | None = None) -> list[MarketRecord]:
    decoded = [decode_market_record(r.record_type, r.payload) for r in read_tape(tape)]
    if symbol is None:
        return decoded
    return [r for r in decoded if not isinstance(r, RawMessage) and r.symbol == symbol]


def count(tape: Path, kind: type, symbol: str) -> int:
    return sum(isinstance(r, kind) for r in records(tape, symbol)) if tape.exists() else 0


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT_SECONDS):
        while not condition():
            await asyncio.sleep(0.05)


def assert_book_is_continuous(events: list[MarketRecord]) -> None:
    """Every update follows the book before it, except across a Gap and the snapshot after it."""
    book: int | None = None
    for event in events:
        match event:
            case BookSnapshot(venue_sequence=sequence):
                book = sequence
            case Gap(first_venue_sequence=first):
                assert book is None or first == book + 1
                book = None
            case BookUpdate(first_venue_sequence=first, last_venue_sequence=last):
                assert book is not None
                assert first <= book + 1 <= last
                book = last


def test_both_symbols_are_recorded_with_a_synced_book_and_trades(tmp_path: Path) -> None:
    venue = FakeBinance()

    async def scenario() -> None:
        async with venue.running():
            recorder = asyncio.create_task(record(config_for(venue, tmp_path)))
            await until(lambda: all(count(tmp_path, BookUpdate, s) > 3 for s in SYMBOLS))
            recorder.cancel()
            await asyncio.wait([recorder])

    asyncio.run(scenario())

    assert venue.streams_requested == [
        "btcusdt@depth@100ms",
        "btcusdt@trade",
        "ethusdt@depth@100ms",
        "ethusdt@trade",
    ]
    for symbol in SYMBOLS:
        assert count(tmp_path, Trade, symbol) > 0
        assert count(tmp_path, Gap, symbol) == 0
        assert_book_is_continuous(records(tmp_path, symbol))


def test_forced_disconnect_reconnects_records_the_gap_and_resyncs(tmp_path: Path) -> None:
    venue = FakeBinance()

    async def scenario() -> None:
        async with venue.running():
            recorder = asyncio.create_task(record(config_for(venue, tmp_path)))
            await until(lambda: all(count(tmp_path, BookUpdate, s) > 3 for s in SYMBOLS))
            venue.disconnect()
            await until(lambda: all(count(tmp_path, BookSnapshot, s) > 1 for s in SYMBOLS))
            recorder.cancel()
            await asyncio.wait([recorder])

    asyncio.run(scenario())

    for symbol in SYMBOLS:
        events = records(tmp_path, symbol)
        assert count(tmp_path, Gap, symbol) == 1
        assert_book_is_continuous(events)


def test_silent_connection_is_replaced(tmp_path: Path) -> None:
    venue = FakeBinance(sequence={})

    async def scenario() -> None:
        async with venue.running():
            config = config_for(venue, tmp_path)
            silent = RecorderConfig(
                tape_directory=config.tape_directory,
                stream_url=config.stream_url,
                rest_url=config.rest_url,
                initial_backoff_seconds=0.01,
                silence_timeout_seconds=0.1,
            )
            recorder = asyncio.create_task(record(silent))
            await until(lambda: venue.streams_requested.count("btcusdt@trade") > 1)
            recorder.cancel()
            await asyncio.wait([recorder])

    asyncio.run(scenario())


def test_refused_snapshot_is_retried_no_sooner_than_binance_asks(tmp_path: Path) -> None:
    venue = FakeBinance(refuse_snapshots=[(429, {"Retry-After": "1"})])

    async def scenario() -> float:
        async with venue.running():
            recorder = asyncio.create_task(record(config_for(venue, tmp_path)))
            await until(lambda: not venue.refuse_snapshots)
            refused_at = asyncio.get_running_loop().time()
            await until(lambda: len(venue.snapshots_served) > 0)
            waited = asyncio.get_running_loop().time() - refused_at
            await until(lambda: all(count(tmp_path, BookSnapshot, s) > 0 for s in SYMBOLS))
            recorder.cancel()
            await asyncio.wait([recorder])
            return waited

    assert asyncio.run(scenario()) > 0.8


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGKILL])
def test_restarted_process_continues_the_tape_with_the_downtime_as_a_gap(
    tmp_path: Path, stop: signal.Signals
) -> None:
    venue = FakeBinance()

    async def run_until_updates(minimum: int) -> int | None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "meridian.recorder",
            env={
                "MERIDIAN_TAPE_DIR": str(tmp_path / "tape"),
                "MERIDIAN_STREAM_URL": f"ws://127.0.0.1:{venue.port}",
                "MERIDIAN_REST_URL": f"http://127.0.0.1:{venue.port}",
            },
        )
        try:
            await until(
                lambda: all(count(tmp_path / "tape", BookUpdate, s) >= minimum for s in SYMBOLS)
            )
        finally:
            process.send_signal(stop)
        return await process.wait()

    async def scenario() -> list[int | None]:
        async with venue.running():
            first = await run_until_updates(5)
            recorded = max(count(tmp_path / "tape", BookUpdate, s) for s in SYMBOLS)
            return [first, await run_until_updates(recorded + 5)]

    exit_codes = asyncio.run(scenario())

    assert exit_codes == ([0, 0] if stop == signal.SIGTERM else [-signal.SIGKILL] * 2)
    for symbol in SYMBOLS:
        events = records(tmp_path / "tape", symbol)
        assert sum(isinstance(event, Gap) for event in events) == 1
        assert_book_is_continuous(events)


def test_backoff_doubles_to_its_maximum_and_resets() -> None:
    backoff = Backoff(1, 5)

    delays = [backoff.next_delay() for _ in range(5)]
    backoff.reset()

    for delay, ceiling in zip(delays, [1, 2, 4, 5, 5], strict=True):
        assert ceiling / 2 <= delay <= ceiling
    assert backoff.next_delay() <= 1


def test_config_reads_the_environment_and_defaults_to_binance_market_data_hosts() -> None:
    config = RecorderConfig.from_env({"MERIDIAN_TAPE_DIR": "/data/tape"})
    custom = RecorderConfig.from_env({"MERIDIAN_TAPE_DIR": "t", "MERIDIAN_SYMBOLS": "btcusdt"})

    assert config.streams_url == (
        "wss://data-stream.binance.vision/stream?streams="
        "btcusdt@depth@100ms/btcusdt@trade/ethusdt@depth@100ms/ethusdt@trade"
    )
    assert config.rest_url == "https://data-api.binance.vision"
    assert custom.symbols == ("BTCUSDT",)


@pytest.mark.parametrize(
    "env", [{}, {"MERIDIAN_TAPE_DIR": "t", "MERIDIAN_SYMBOLS": "BTCUSDT,,ETH/USDT"}]
)
def test_invalid_environment_is_refused(env: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="MERIDIAN_"):
        RecorderConfig.from_env(env)
