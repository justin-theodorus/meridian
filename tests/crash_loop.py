"""Killing a live Simulator over and over while it trades, and checking what each restart rebuilds.

After every kill the whole Tape is fed to an engine that never restarts. Whatever that engine emits,
and the output hash each symbol has at each Tape offset, is what the Simulator must have reported in every
one of its lives. Its book must be the one a restart rebuilds.
"""

import asyncio
import os
import random
import signal
import statistics
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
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
    ioc,
    limit,
    market,
    start_process,
    until_up,
)

from meridian._core import TapeReader
from meridian.engine import (
    Engine,
    LiveEngine,
    OrderCanceled,
    OrderExpired,
    OrderFilled,
    QueueModel,
)
from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import (
    CancelReported,
    ExpiryReported,
    FillReported,
    Side,
    Symbol,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
    VenueUpdate,
)
from meridian.marketdata import Side as MarketSide
from meridian.simulator.core import from_units, to_units
from meridian.simulator.messages import Progress
from meridian.simulator.service import SimulatorConfig
from meridian.simulator.tape_codec import (
    CancelCommand,
    OrderRecordType,
    SubmitCommand,
    decode_order_command,
    encode_order_command,
)

# Small enough that kills also land while a segment is being closed.
SEGMENT_BYTES = 64 * 1024
MAX_TRADING_SECONDS = 1.0
EARLY_KILL_CHANCE = 0.25
CANCEL_CHANCE = 0.3
IOC_CHANCE = 0.2
MARKET_CHANCE = 0.1
EMPTIED_LEVEL_CHANCE = 0.2
MARKET_STEP_SECONDS = 0.002
MAX_ORDER_PAUSE_SECONDS = 0.004
POLL_SECONDS = 0.002
TRADERS = 4
SWEEPER = UUID(int=3)
# Beyond every price the market and the traders use, and more than they ever leave in the book.
SWEEPS = ((Side.BUY, "1000"), (Side.SELL, "1"))
SWEEP_QUANTITY = "1000000"

HASH_OF_NO_EVENTS = f"{Engine().output_hash:016x}"

_EPOCH = datetime.fromtimestamp(0, UTC)


@dataclass
class TapeEngine:
    """The Simulator's engine on a Tape, without the Simulator."""

    engine: LiveEngine
    tape_end: int = 0
    events: list[tuple[int, int, object]] = field(default_factory=list)

    @classmethod
    @contextmanager
    def on(cls, tape: Path) -> Iterator["TapeEngine"]:
        """Replay a Tape as a restart does."""
        ignored = os.open(os.devnull, os.O_WRONLY)
        try:
            engine = LiveEngine(tape, ignored)
            try:
                yield cls(engine, engine.matched_to, list(engine.take_events()))
            finally:
                engine.stop()
        finally:
            os.close(ignored)

    def push(self, offset: int, timestamp_ns: int, record_type: int, payload: bytes) -> None:
        assert offset == self.tape_end, "the Tape misses records"
        self.engine.push(offset, timestamp_ns, record_type, payload)
        self.tape_end = offset + 1

    def output_hashes(self) -> dict[str, str]:
        """By symbol, once everything pushed is matched."""
        while self.engine.matched_to < self.tape_end:
            self.events += self.engine.take_events()  # Raises if an engine failed.
            time.sleep(0)
        self.events += self.engine.take_events()
        return {
            symbol: f"{output_hash:016x}"
            for symbol, (_, output_hash) in self.engine.progress.items()
        }

    def sweep(self) -> list[tuple[int, int, object]]:
        """Trade through the whole book, which spoils the engine for anything else.

        The fills name every price, size, resting order and Queue estimate in it.
        """
        self.output_hashes()
        self.events.clear()
        for symbol in Symbol:
            for side, price in SWEEPS:
                order_id = self.tape_end
                sweep = SubmitCommand(
                    account_id=SWEEPER,
                    venue_client_order_id=f"last-{order_id}",
                    symbol=symbol,
                    side=MarketSide(side),
                    price=to_units(Decimal(price), "price"),
                    quantity=to_units(Decimal(SWEEP_QUANTITY), "quantity"),
                )
                self.push(order_id, 0, *encode_order_command(sweep))
                self.push(self.tape_end, 0, *encode_order_command(CancelCommand(symbol, order_id)))
        self.output_hashes()
        return self.events


class Witness:
    """Remembers what every life of the Simulator said and checks it against the Tape."""

    def __init__(self, tape: Path, empty_tape: Path) -> None:
        self._tape = tape
        self._empty_tape = empty_tape
        self.hashes: dict[int, dict[str, str]] = {}
        """The output hash of each symbol by the Tape offset up to which it was reported."""
        self.acknowledged: set[VenueOrderRef] = set()
        self.orders: dict[int, VenueOrderRef] = {}
        self.updates: list[VenueUpdate] = []
        """All that the last life could tell a new gateway."""
        self.tape_end = 0
        self._tape_checksum = 0

    def heard(self, symbol: str, tape_offset: int, output_hash: str) -> None:
        known = self.hashes.setdefault(tape_offset, {}).setdefault(symbol, output_hash)
        assert known == output_hash, (
            f"the output hash of {symbol} at Tape offset {tape_offset} changed"
        )

    def check(self, updates: list[VenueUpdate]) -> None:
        """Check a dead Simulator's Tape against the updates it sent and all hashes so far."""
        with TapeEngine.on(self._empty_tape) as uncrashed, TapeEngine.on(self._tape) as rebuilt:
            self._feed(uncrashed)
            assert rebuilt.tape_end == uncrashed.tape_end
            assert rebuilt.output_hashes() == uncrashed.output_hashes()
            assert rebuilt.events == uncrashed.events
            self.updates = self._as_updates(uncrashed.events)
            assert updates == self.updates[: len(updates)]
            assert self.acknowledged <= set(self.orders.values()), "an acknowledged order is gone"
            assert rebuilt.sweep() == uncrashed.sweep(), "the rebuilt book differs"

    def _feed(self, uncrashed: TapeEngine) -> None:
        checksum = 0
        for offset, timestamp_ns, record_type, payload in TapeReader(self._tape):
            uncrashed.push(offset, timestamp_ns, record_type, payload)
            if record_type == OrderRecordType.SUBMIT:
                command = decode_order_command(record_type, payload)
                assert isinstance(command, SubmitCommand)
                self.orders[offset] = VenueOrderRef(
                    command.account_id, command.venue_client_order_id
                )
            tape_end = offset + 1
            if tape_end in self.hashes:
                output_hashes = uncrashed.output_hashes()
                for symbol, heard in self.hashes[tape_end].items():
                    # A symbol can be heard of just before its first record is matched.
                    assert output_hashes.get(symbol, HASH_OF_NO_EVENTS) == heard, (
                        f"the output hash of {symbol} at Tape offset {tape_end} is not the Tape's"
                    )
            checksum = zlib.crc32(b"%d %d" % (timestamp_ns, record_type), checksum)
            checksum = zlib.crc32(payload, checksum)
            if tape_end == self.tape_end:
                assert checksum == self._tape_checksum, "the restart changed the Tape"
        assert uncrashed.tape_end >= self.tape_end, "the restart lost records"
        assert uncrashed.tape_end >= max(self.hashes, default=0), "matched what is not on the Tape"
        self.tape_end, self._tape_checksum = uncrashed.tape_end, checksum

    def _as_updates(self, events: list[tuple[int, int, object]]) -> list[VenueUpdate]:
        updates: list[VenueUpdate] = []
        for _, timestamp_ns, event in events:
            match event:
                case OrderFilled(fill_id=fill, order_id=order):
                    updates.append(
                        FillReported(
                            ref=self.orders[order],
                            venue_fill_id=f"{fill.tape_offset}-{fill.index}",
                            price=from_units(event.price),
                            quantity=from_units(event.quantity),
                            fee=Decimal(0),
                            fee_asset="USDT",
                            filled_at=_EPOCH + timedelta(microseconds=timestamp_ns // 1000),
                        )
                    )
                case OrderCanceled(order_id=order):
                    updates.append(CancelReported(self.orders[order]))
                case OrderExpired(order_id=order):
                    updates.append(ExpiryReported(self.orders[order]))
        return updates


@dataclass(frozen=True, slots=True)
class Recovery:
    tape_records: int
    seconds: float
    """From starting the process until it answers requests."""


@dataclass
class Report:
    recoveries: list[Recovery] = field(default_factory=list)
    """The first is the start on an empty Tape."""
    early_kills: int = 0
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
            f"Kill -9 rebuild loop: {len(rebuilds)} rebuilds after a kill, plus "
            f"{self.early_kills} right after a restart; {self.torn_tails} torn tails\n"
            f"  identical: {self.hashes_compared} output hashes, {self.updates_repeated} repeated "
            f"updates; {self.orders} orders, {self.fills} fills\n"
            f"  recovery time: median {statistics.median(seconds):.3f} s, max {max(seconds):.3f} s;"
            f" last {last.seconds:.3f} s for {last.tape_records} records;"
            f" {first.seconds:.3f} s on an empty Tape"
        )


class CrashLoop:
    def __init__(self, binance: FakeBinance, config: SimulatorConfig, witness: Witness) -> None:
        self._binance = binance
        self._config = config
        self._witness = witness
        self._order_count = 0
        self._updates: list[VenueUpdate] = []
        """Every update heard before the last kill."""
        self.report = Report()

    @classmethod
    async def run(cls, directory: Path, *, kills: int, queue_model: QueueModel) -> Report:
        """Check the rebuild after each of `kills` kills at random moments."""
        binance = FakeBinance(is_ticking=False)
        tape, empty_tape = directory / "tape", directory / "empty-tape"
        empty_tape.mkdir()
        async with binance.running():
            config = replace(
                config_for(binance, tape), segment_bytes=SEGMENT_BYTES, queue_model=queue_model
            )
            loop = cls(binance, config, Witness(tape, empty_tape))
            await loop._live_and_die()
            for _ in range(kills):
                if random.random() < EARLY_KILL_CHANCE:
                    await loop._die_early()
                await loop._live_and_die()
        return loop.report

    async def _die_early(self) -> None:
        """Kill a restart while it starts, replays the Tape or resyncs its books."""
        process = await start_process(self._config)
        await asyncio.sleep(random.uniform(0, 2 * self.report.recoveries[-1].seconds))
        await _kill(process)
        self.report.early_kills += 1
        self._witness.check([])

    async def _live_and_die(self) -> None:
        """Start, check the rebuilt book, trade, and be killed. Then check all it ever said."""
        tape_records = self._witness.tape_end
        started = time.monotonic()
        process = await start_process(self._config)
        try:
            async with _life(self._binance, self._config, self._witness) as life:
                await until_up(life.session.http)
                seconds = time.monotonic() - started
                self.report.recoveries.append(Recovery(tape_records, seconds))
                await self._trade_until_killed(life, process)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

        self._witness.check(life.updates)
        self._updates = life.updates

        self.report.hashes_compared = sum(map(len, self._witness.hashes.values()))
        self.report.orders = len(self._witness.orders)
        self.report.fills = sum(isinstance(u, FillReported) for u in self._witness.updates)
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
            await asyncio.sleep(random.uniform(0, MAX_TRADING_SECONDS))
            life.is_killed = True
            await _kill(process)
            market.cancel()

    async def _check_repeated_updates(self, life: "_Life") -> None:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            while len(life.updates) < len(self._updates):
                await asyncio.sleep(POLL_SECONDS)
        assert life.updates[: len(self._updates)] == self._updates
        self.report.updates_repeated += len(self._updates)

    async def _sweep_books(self, life: "_Life") -> None:
        """Fill every order the restarted process rebuilt, before its first new ones.

        Its Market liquidity is already that of the resync by then. `TapeEngine.sweep` compares
        what it was before.
        """
        async with asyncio.timeout(TIMEOUT_SECONDS):
            for symbol in Symbol:
                for side, price in SWEEPS:
                    sweep = limit(
                        SWEEPER, self._next_order_id("sweep"), side, price, SWEEP_QUANTITY
                    )
                    await life.session.submit_once_synced(replace(sweep, symbol=symbol))
                    await life.session.venue.cancel(sweep.ref, symbol)
            await life.catch_up()

    async def _move_market(self) -> None:
        trade_id = 0
        while True:
            for symbol in Symbol:
                self._binance.venue_sequence[symbol] += 1
                venue_sequence = self._binance.venue_sequence[symbol]
                trade_id += 1
                self._binance.send(
                    trade(
                        symbol,
                        trade_id,
                        price=self._price(995, 1015),
                        size=self._size(),
                        is_sell=random.choice((True, False)),
                    ),
                    depth_update(
                        symbol,
                        venue_sequence,
                        venue_sequence,
                        bids=self._levels(990, 1004),
                        asks=self._levels(1006, 1020),
                    ),
                )
            await asyncio.sleep(MARKET_STEP_SECONDS)

    async def _trade(self, venue: SimulatorVenue) -> None:
        open_orders: list[VenueOrder] = []
        while True:
            if open_orders and random.random() < CANCEL_CHANCE:
                order = open_orders.pop(random.randrange(len(open_orders)))
                await venue.cancel(order.ref, order.symbol)
            else:
                order = self._random_order()
                try:
                    await venue.submit(order)
                except VenueRejectedError:  # The feed has no current book for it just now.
                    await asyncio.sleep(0.01)
                    continue
                self._witness.acknowledged.add(order.ref)
                open_orders.append(order)
            await asyncio.sleep(random.uniform(0, MAX_ORDER_PAUSE_SECONDS))

    def _random_order(self) -> VenueOrder:
        account, side = random.choice((ALICE, BOB)), random.choice(tuple(Side))
        order_id, price, size = self._next_order_id("order"), self._price(990, 1020), self._size()
        kind = random.random()
        if kind < MARKET_CHANCE:
            order = market(account, order_id, side, size)
        elif kind < MARKET_CHANCE + IOC_CHANCE:
            order = ioc(account, order_id, side, price, size)
        else:
            order = limit(account, order_id, side, price, size)
        return replace(order, symbol=random.choice(tuple(Symbol)))

    def _next_order_id(self, kind: str) -> str:
        self._order_count += 1
        return f"{kind}-{self._order_count}"

    def _price(self, lowest: int, highest: int) -> str:
        return f"{random.randint(lowest, highest) / 10:.1f}"

    def _size(self) -> str:
        return f"{random.randint(1, 3000) / 1000:.3f}"

    def _levels(self, lowest: int, highest: int) -> Levels:
        return [
            (
                self._price(lowest, highest),
                "0" if random.random() < EMPTIED_LEVEL_CHANCE else self._size(),
            )
            for _ in range(random.randint(1, 4))
        ]


async def _kill(process: asyncio.subprocess.Process) -> None:
    process.kill()
    exit_code = await process.wait()
    assert exit_code == -signal.SIGKILL, f"the Simulator exited by itself with {exit_code}"


@dataclass
class _Life:
    """What one process of the Simulator said between its start and its kill."""

    session: Session
    witness: Witness
    updates: list[VenueUpdate] = field(default_factory=list)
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
            await asyncio.sleep(POLL_SECONDS)

    async def record_updates(self) -> None:
        async for update in self.session.venue.updates():
            self.updates.append(update)

    async def catch_up(self) -> None:
        """Return once everything on the Tape by now is matched, with the hash recorded."""
        tape_end = (await self._progress()).tape_end
        while (await self._progress()).matched_to < tape_end:
            await asyncio.sleep(POLL_SECONDS)

    async def _progress(self) -> Progress:
        response = await self.session.http.get("/v1/progress")
        progress = Progress.model_validate_json(response.raise_for_status().content)
        for symbol, reached in progress.symbols.items():
            self.witness.heard(symbol, reached.matched_to, reached.output_hash)
        return progress


@asynccontextmanager
async def _life(
    binance: FakeBinance, config: SimulatorConfig, witness: Witness
) -> AsyncIterator[_Life]:
    """A new gateway, so it hears every update from the start of the Tape."""
    url = f"http://{config.host}:{config.port}"
    async with (
        SimulatorVenue(url) as venue,
        httpx.AsyncClient(base_url=url, timeout=TIMEOUT_SECONDS) as http,
    ):
        yield _Life(Session(binance, venue, http), witness)
