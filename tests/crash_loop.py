"""Killing a live Simulator over and over while it trades, and checking what each restart rebuilds.

One engine that never restarts is fed the same Tape. Whatever it emits, and the output hash it has
at each Tape offset, is what the killed Simulator must have reported before and after every kill.
"""

import asyncio
import os
import random
import statistics
import time
from collections.abc import AsyncIterator, Awaitable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

import httpx
from fake_binance import FakeBinance, Levels, depth_update, trade
from simulator_session import (
    ALICE,
    BOB,
    TIMEOUT_SECONDS,
    Session,
    config_for,
    limit,
    start_process,
    until_up,
)

from meridian._core import TapeReader
from meridian.engine import LiveEngine, OrderCanceled, OrderFilled
from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import (
    FillReported,
    Side,
    Symbol,
    VenueOrder,
    VenueRejectedError,
    VenueUpdate,
)
from meridian.simulator.core import from_units
from meridian.simulator.messages import Progress
from meridian.simulator.service import SimulatorConfig
from meridian.simulator.tape_codec import OrderRecordType, SubmitCommand, decode_order_command

# Small enough that kills also land while a segment is being closed.
SEGMENT_BYTES = 64 * 1024
MAX_TRADING_SECONDS = 1.0
RESTARTS_KILLED_EARLY = 0.25
TRADERS = 4
SWEEPER = UUID(int=3)

type Update = tuple[object, ...]
"""A fill or cancel as the gateway hears of it."""


def _reported(update: VenueUpdate) -> Update:
    order = update.ref.venue_client_order_id
    if isinstance(update, FillReported):
        return order, update.venue_fill_id, update.price, update.quantity
    return order, "canceled"


class UncrashedEngine:
    """The reference: one engine across every kill, fed the Tape and nothing else."""

    def __init__(self, engine: LiveEngine) -> None:
        self._engine = engine
        self._orders: dict[int, str] = {}
        self.tape_end = 0
        self.updates: list[Update] = []

    @classmethod
    @contextmanager
    def running(cls, empty_tape: Path) -> Iterator["UncrashedEngine"]:
        empty_tape.mkdir()
        ignored = os.open(os.devnull, os.O_WRONLY)
        engine = LiveEngine(empty_tape, ignored)
        try:
            yield cls(engine)
        finally:
            engine.stop()
            os.close(ignored)

    @property
    def orders(self) -> set[str]:
        return set(self._orders.values())

    def follow(self, tape: Path, reported_hashes: Mapping[int, str]) -> None:
        """Match what the Tape gained, comparing every hash the Simulator reported on the way."""
        for offset, timestamp_ns, record_type, payload in TapeReader(
            tape, from_offset=self.tape_end
        ):
            assert offset == self.tape_end, "the Tape lost records"
            if record_type == OrderRecordType.SUBMIT:
                command = decode_order_command(record_type, payload)
                assert isinstance(command, SubmitCommand)
                self._orders[offset] = command.venue_client_order_id
            self._engine.push(offset, timestamp_ns, record_type, payload)
            self.tape_end = offset + 1
            if self.tape_end in reported_hashes:
                assert self._output_hash() == reported_hashes[self.tape_end], (
                    f"the output hash differs at Tape offset {offset}"
                )
        assert max(reported_hashes, default=0) <= self.tape_end, "matched what is not on the Tape"
        self._output_hash()
        for _, _, event in self._engine.take_events():
            match event:
                case OrderFilled(fill_id=fill, order_id=order):
                    fill_id = f"{fill.tape_offset}-{fill.index}"
                    price, quantity = from_units(event.price), from_units(event.quantity)
                    self.updates.append((self._orders[order], fill_id, price, quantity))
                case OrderCanceled(order_id=order):
                    self.updates.append((self._orders[order], "canceled"))

    def _output_hash(self) -> str:
        """Wait for the engine's thread to match everything pushed."""
        while (progress := self._engine.progress)[0] < self.tape_end:
            time.sleep(0)
        return f"{progress[1]:016x}"


@dataclass(frozen=True, slots=True)
class Recovery:
    tape_records: int
    seconds: float
    """From starting the process until it answers requests."""


@dataclass
class Report:
    seed: int
    recoveries: list[Recovery] = field(default_factory=list)
    """The first is the start on an empty Tape."""
    kills_while_recovering: int = 0
    hashes_compared: int = 0
    updates_repeated: int = 0
    orders: int = 0
    fills: int = 0
    torn_tails: int = 0

    def __str__(self) -> str:
        first, *rebuilds = self.recoveries
        seconds = [rebuild.seconds for rebuild in rebuilds]
        last = rebuilds[-1]
        return (
            f"Kill -9 rebuild loop, seed {self.seed}: {len(rebuilds)} rebuilds after a kill, plus "
            f"{self.kills_while_recovering} kills while recovering; {self.torn_tails} torn tails\n"
            f"  identical: {self.hashes_compared} output hashes, {self.updates_repeated} repeated "
            f"updates; {self.orders} orders, {self.fills} fills\n"
            f"  recovery time: median {statistics.median(seconds):.3f} s, max {max(seconds):.3f} s;"
            f" last {last.seconds:.3f} s for {last.tape_records} records;"
            f" {first.seconds:.3f} s on an empty Tape"
        )


class CrashLoop:
    def __init__(self, binance: FakeBinance, config: SimulatorConfig, seed: int) -> None:
        self._binance = binance
        self._config = config
        self._random = random.Random(seed)
        self._reference: UncrashedEngine
        self._order_count = 0
        self._acknowledged: set[str] = set()
        self._updates: list[Update] = []
        """Every update heard before the last kill."""
        self.report = Report(seed)

    @classmethod
    async def run(cls, directory: Path, *, kills: int, seed: int) -> Report:
        """Check the rebuild after each of `kills` kills at random moments."""
        binance = FakeBinance(is_ticking=False)
        with UncrashedEngine.running(directory / "never-restarted") as reference:
            async with binance.running():
                config = replace(
                    config_for(binance, directory / "tape"), segment_bytes=SEGMENT_BYTES
                )
                loop = cls(binance, config, seed)
                loop._reference = reference
                await loop._live_and_die()
                for _ in range(kills):
                    if loop._random.random() < RESTARTS_KILLED_EARLY:
                        await loop._die_while_recovering()
                    await loop._live_and_die()
        return loop.report

    async def _die_while_recovering(self) -> None:
        process = await start_process(self._config)
        await asyncio.sleep(self._random.uniform(0, self.report.recoveries[-1].seconds))
        process.kill()
        await process.wait()
        self.report.kills_while_recovering += 1
        self._reference.follow(self._config.feed.tape_directory, {})

    async def _live_and_die(self) -> None:
        """Start, check the rebuilt book, trade, and be killed. Then check all it ever said."""
        tape_records = self._reference.tape_end
        self._binance.streams_requested.clear()
        started = time.monotonic()
        process = await start_process(self._config)
        try:
            async with _life(self._binance, self._config) as life:
                await until_up(life.session.http)
                seconds = time.monotonic() - started
                self.report.recoveries.append(Recovery(tape_records, seconds))
                await self._trade_until_killed(life, process)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

        self._reference.follow(self._config.feed.tape_directory, life.hashes)
        assert life.updates == self._reference.updates[: len(life.updates)]
        assert self._acknowledged <= self._reference.orders, "an acknowledged order is gone"
        self._updates = life.updates

        self.report.hashes_compared += len(life.hashes)
        self.report.orders = len(self._reference.orders)
        self.report.fills = sum(update[1] != "canceled" for update in self._reference.updates)
        self.report.torn_tails = len(list(self._config.feed.tape_directory.glob("*.torn-*")))

    async def _trade_until_killed(self, life: "_Life", process: asyncio.subprocess.Process) -> None:
        async with asyncio.TaskGroup() as tasks:
            market = tasks.create_task(self._move_market())
            tasks.create_task(life.until_killed(life.record_hashes()))
            tasks.create_task(life.until_killed(life.record_updates()))
            await self._check_repeated_updates(life)
            await self._sweep_books(life)
            for _ in range(TRADERS):
                tasks.create_task(life.until_killed(self._trade(life.session.venue)))
            await asyncio.sleep(self._random.uniform(0, MAX_TRADING_SECONDS))
            life.is_killed = True
            process.kill()
            await process.wait()
            market.cancel()

    async def _check_repeated_updates(self, life: "_Life") -> None:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            while len(life.updates) < len(self._updates):
                await asyncio.sleep(0.005)
        assert life.updates[: len(self._updates)] == self._updates
        self.report.updates_repeated += len(self._updates)

    async def _sweep_books(self, life: "_Life") -> None:
        """Trade through all of the rebuilt book before anything else touches it.

        The fills name every price, size, resting order and Queue estimate in it, so the output
        hash after them is that of the uncrashed engine only if the whole book is.
        """
        async with asyncio.timeout(TIMEOUT_SECONDS):
            for symbol in Symbol:
                for side, price in ((Side.BUY, "1000"), (Side.SELL, "1")):
                    sweep = limit(SWEEPER, self._next_order_id("sweep"), side, price, "1000000")
                    await life.session.submit_once_synced(replace(sweep, symbol=symbol))
                    await life.session.venue.cancel(sweep.ref, symbol)
            await life.catch_up()

    async def _move_market(self) -> None:
        trade_id = 0
        while True:
            for symbol in Symbol:
                sequence = self._binance.venue_sequence[symbol] = (
                    self._binance.venue_sequence[symbol] + 1
                )
                trade_id += 1
                self._binance.send(
                    trade(
                        symbol,
                        trade_id,
                        price=self._price(995, 1015),
                        size=self._size(),
                        is_sell=self._random.random() < 0.5,
                    ),
                    depth_update(
                        symbol,
                        sequence,
                        sequence,
                        bids=self._levels(990, 1004),
                        asks=self._levels(1006, 1020),
                    ),
                )
            await asyncio.sleep(0.002)

    async def _trade(self, venue: SimulatorVenue) -> None:
        open_orders: list[VenueOrder] = []
        while True:
            if open_orders and self._random.random() < 0.3:
                order = open_orders.pop(self._random.randrange(len(open_orders)))
                await venue.cancel(order.ref, order.symbol)
            else:
                order = replace(
                    limit(
                        self._random.choice((ALICE, BOB)),
                        self._next_order_id("order"),
                        self._random.choice(tuple(Side)),
                        self._price(990, 1020),
                        self._size(),
                    ),
                    symbol=self._random.choice(tuple(Symbol)),
                )
                try:
                    await venue.submit(order)
                except VenueRejectedError:  # The feed has no current book for it just now.
                    await asyncio.sleep(0.01)
                    continue
                self._acknowledged.add(order.ref.venue_client_order_id)
                open_orders.append(order)
            await asyncio.sleep(self._random.uniform(0, 0.004))

    def _next_order_id(self, kind: str) -> str:
        self._order_count += 1
        return f"{kind}-{self._order_count}"

    def _price(self, lowest: int, highest: int) -> str:
        return f"{self._random.randint(lowest, highest) / 10:.1f}"

    def _size(self) -> str:
        return f"{self._random.randint(1, 3000) / 1000:.3f}"

    def _levels(self, lowest: int, highest: int) -> Levels:
        return [
            (self._price(lowest, highest), "0" if self._random.random() < 0.2 else self._size())
            for _ in range(self._random.randint(1, 4))
        ]


@dataclass
class _Life:
    """What one process of the Simulator said between its start and its kill."""

    session: Session
    hashes: dict[int, str] = field(default_factory=dict)
    """The output hash by the Tape offset up to which it was reported."""
    updates: list[Update] = field(default_factory=list)
    is_killed: bool = False

    async def until_killed(self, work: Awaitable[None]) -> None:
        try:
            await work
        except httpx.TransportError:
            if not self.is_killed:
                raise

    async def record_hashes(self) -> None:
        while True:
            await self._progress()
            await asyncio.sleep(0.002)

    async def record_updates(self) -> None:
        async for update in self.session.venue.updates():
            self.updates.append(_reported(update))

    async def catch_up(self) -> None:
        """Return once everything on the Tape by now is matched, with the hash recorded."""
        tape_end = (await self._progress()).tape_end
        while (await self._progress()).matched_to < tape_end:
            await asyncio.sleep(0.002)

    async def _progress(self) -> Progress:
        response = await self.session.http.get("/v1/progress")
        progress = Progress.model_validate_json(response.raise_for_status().content)
        known = self.hashes.setdefault(progress.matched_to, progress.output_hash)
        assert known == progress.output_hash
        return progress


@asynccontextmanager
async def _life(binance: FakeBinance, config: SimulatorConfig) -> AsyncIterator[_Life]:
    """A new gateway, so it hears every update from the start of the Tape."""
    url = f"http://{config.host}:{config.port}"
    async with SimulatorVenue(url) as venue, httpx.AsyncClient(base_url=url) as http:
        yield _Life(Session(binance, venue, http))
