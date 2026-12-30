"""The live Simulator with no sockets involved: commands onto the Tape, then into the engines."""

import asyncio
import contextlib
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal, Never, Self
from uuid import UUID

from meridian.engine import (
    LiveEngine,
    OrderCanceled,
    OrderExpired,
    OrderFilled,
    OrderRejected,
    QueueModel,
    TopOfBookChanged,
)
from meridian.marketdata import (
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketEvent,
    Side,
    Trade,
    encode_market_record,
)
from meridian.recorder import exclusive_tape
from meridian.simulator.messages import (
    CancelUpdate,
    ExpireUpdate,
    FillUpdate,
    OrderState,
    OrderUpdate,
    Progress,
    SymbolProgress,
    UpdateBatch,
)
from meridian.simulator.tape_codec import (
    CancelCommand,
    OrderCommand,
    SubmitCommand,
    decode_order_command,
    encode_order_command,
    encode_queue_model,
)
from meridian.tape import TapeWriter, tape_segments

QUOTE_ASSET = "USDT"

# Closing a segment compresses it while orders wait, about 0.3 s at this size.
DEFAULT_SEGMENT_BYTES = 8 * 1024 * 1024
_MAX_BATCH = 1000
_MAX_KEPT_TRADES = 10_000
_DECIMAL_PLACES = 8
_EPOCH = datetime.fromtimestamp(0, UTC)

logger = logging.getLogger(__name__)

type OrderKey = tuple[UUID, str]
"""An Account and the Venue client order ID of one of its orders."""


class OrderRejectedError(Exception):
    """The Simulator refuses the order for good."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ConflictError(Exception):
    """The request contradicts what the Simulator already knows."""


class SimulatorStoppedError(Exception):
    """The Tape or the engine failed. Only a restart, which replays the Tape, recovers."""


@dataclass(frozen=True, slots=True)
class SimulatedOrder:
    id: int
    command: SubmitCommand
    filled: int = 0
    ended_as: Literal[OrderState.CANCELED, OrderState.EXPIRED] | None = None
    """How it ended without filling in full."""

    @property
    def state(self) -> OrderState:
        if self.filled == self.command.quantity:
            return OrderState.FILLED
        if self.ended_as is not None:
            return self.ended_as
        return OrderState.PARTIALLY_FILLED if self.filled else OrderState.ACCEPTED

    @property
    def is_open(self) -> bool:
        return self.state in (OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED)


class Simulator:
    """Writes every command to the Tape, matches it, and keeps what became of each order.

    A command is on disk before the engine sees it and before anyone hears about it (ADR 0008).
    Commands that arrive together share one fsync. Opening an existing Tape replays it, which
    rebuilds the book and the orders and repeats every update with the fill IDs it had before.
    """

    def __init__(
        self,
        writer: TapeWriter,
        engine: LiveEngine,
        symbols: Collection[str],
        tape_id: int | None,
    ) -> None:
        self._writer = writer
        self._engine = engine
        self._symbols = frozenset(symbols)
        self._tape_id = tape_id
        """The timestamp of the Tape's first record, or None while it has none."""
        self._synced_symbols: dict[str, int] = {}
        """Those with a current book, and the Tape offset it has been current from."""
        self._new_trades: deque[Trade] = deque(maxlen=_MAX_KEPT_TRADES)
        self._unmatched: list[tuple[int, int, int, bytes]] = []
        self._failure: asyncio.Future[Never] = asyncio.get_running_loop().create_future()

        self._orders: dict[OrderKey, SimulatedOrder] = {}
        self._open_orders: dict[int, OrderKey] = {}
        self._lookup_ids: dict[OrderKey, str] = {}
        self._balances: defaultdict[UUID, defaultdict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )
        self._updates: deque[tuple[int, list[OrderUpdate]]] = deque()
        """Not yet dealt with by the gateway, grouped by the Tape offset that caused them."""
        self._cursor: int | None = None
        self._has_updates = asyncio.Event()

        for offset, record_type, payload in engine.recovered_orders:
            command = decode_order_command(record_type, payload)
            if isinstance(command, SubmitCommand):
                self._register(offset, command)
        self._take_engine_events()

    @classmethod
    @contextmanager
    def open(
        cls,
        directory: Path,
        symbols: Collection[str],
        *,
        segment_bytes: int = DEFAULT_SEGMENT_BYTES,
        queue_model: QueueModel | None = None,
    ) -> Iterator[Self]:
        """Replay the Tape and go on from its end. Needs a running event loop.

        The Queue model is chosen when a Tape is new and proportional by default. Replaying with
        another one would change fills already reported, so it raises ValueError when
        `queue_model` is not the Tape's. None takes the Tape's.
        """
        if unsupported := [symbol for symbol in symbols if not _has_quote_asset(symbol)]:
            raise ValueError(f"the Simulator trades {QUOTE_ASSET} pairs only, not {unsupported}")
        loop = asyncio.get_running_loop()
        with (
            exclusive_tape(directory),
            TapeWriter(directory, segment_bytes=segment_bytes) as writer,
            _pipe() as (wake_reader, wake_writer),
        ):
            started = time.monotonic()
            if writer.next_offset == 0 and queue_model is QueueModel.PESSIMISTIC:
                writer.append(time.time_ns(), *encode_queue_model(queue_model))
                writer.sync()
            engine = LiveEngine(directory, wake_writer)
            try:
                if queue_model not in (None, engine.queue_model):
                    raise ValueError(
                        f"the Tape in {directory} was started with the "
                        f"{engine.queue_model.name.lower()} Queue model"
                    )
                segments = tape_segments(directory)
                tape_id = segments[0].first_timestamp_ns if segments else None
                simulator = cls(writer, engine, symbols, tape_id)
                logger.info(
                    "Replayed the Tape to offset %d in %.3f s: %d orders, %d of them open, "
                    "%s Queue model",
                    writer.next_offset,
                    time.monotonic() - started,
                    len(simulator._orders),
                    len(simulator._open_orders),
                    engine.queue_model.name.lower(),
                )
                loop.add_reader(wake_reader, simulator._on_wake, wake_reader)
                try:
                    yield simulator
                finally:
                    loop.remove_reader(wake_reader)
            finally:
                engine.stop()

    async def failed(self) -> Never:
        """Wait until the Tape or the engine fails, and raise why."""
        await asyncio.wait([self._failure])
        raise SimulatorStoppedError from self._failure.exception()

    # Market data

    def append_market(self, events: Iterable[MarketEvent], receive_ts_ns: int) -> None:
        for event in events:
            record_type, payload = encode_market_record(event)
            offset = self._append(receive_ts_ns, record_type, payload)
            # The normalizer only passes on an update that follows the book.
            if isinstance(event, BookSnapshot | BookUpdate):
                self._synced_symbols.setdefault(event.symbol, offset)
            elif isinstance(event, Gap):
                self._synced_symbols.pop(event.symbol, None)
            else:
                self._new_trades.append(event)

    def suspend_books(self) -> None:
        """Take no orders until each book is known to be current again."""
        self._synced_symbols.clear()

    def top_of_book(self, symbol: str) -> TopOfBookChanged | None:
        """The best bid and ask of Market liquidity, or None while there is no current book."""
        # Read first, so that the top is at least as new.
        matched_to, _ = self._engine.progress.get(symbol, (0, 0))
        synced_at = self._synced_symbols.get(symbol)
        if synced_at is None or matched_to <= synced_at:
            return None
        return self._engine.top_of_book(symbol)

    def take_trades(self) -> list[Trade]:
        """The public trades since the last call, of every symbol, oldest first."""
        trades = list(self._new_trades)
        self._new_trades.clear()
        return trades

    # The Venue interface

    async def submit(self, command: SubmitCommand, lookup_id: str | None = None) -> SimulatedOrder:
        """Place an order, returning once it is on the Tape for good. Safe to repeat."""
        key = (command.account_id, command.venue_client_order_id)
        order = self._orders.get(key)
        if order is None:
            order = self._place(key, command, lookup_id)
        elif order.command != command:
            raise ConflictError("another order already has this Venue client order ID")
        await self._committed()
        return self._orders[key]

    async def cancel(self, key: OrderKey) -> bool:
        """Request a cancel, whose outcome comes as an update. False if there is no such order."""
        order = self._orders.get(key)
        if order is None:
            return False
        if order.is_open:
            self._append_order(CancelCommand(order.command.symbol, order.id))
        await self._committed()
        return True

    async def look_up(self, key: OrderKey) -> SimulatedOrder | str:
        """Return the order, or the lookup ID that placing it now takes."""
        self._raise_if_failed()
        if key in self._orders:
            # A submit may have placed it a moment ago, with its commit still to come.
            await self._committed()
            return self._orders[key]
        self._lookup_ids[key] = secrets.token_hex(8)
        return self._lookup_ids[key]

    async def updates_after(
        self, cursor: int | None, wait_seconds: float, tape_id: int | None = None
    ) -> UpdateBatch:
        """Forget the updates up to `cursor` and return the next ones, waiting for the first.

        Without a cursor, start with the oldest one nobody has dealt with.
        """
        if cursor is not None:
            if tape_id is not None and tape_id != self._tape_id:
                raise ConflictError("the cursor is of another Tape")
            if cursor >= self._writer.next_offset:
                raise ConflictError("the cursor is past the end of this Tape")
            while self._updates and self._updates[0][0] <= cursor:
                self._updates.popleft()
            self._cursor = cursor
        if not self._updates:
            self._has_updates.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(wait_seconds):
                    await self._has_updates.wait()
        batch: list[OrderUpdate] = []
        end = self._cursor
        for offset, updates in self._updates:
            if len(batch) >= _MAX_BATCH:
                break
            batch.extend(updates)
            end = offset
        return UpdateBatch(updates=batch, cursor=end, tape_id=self._tape_id)

    def balances(self, account_id: UUID) -> dict[str, Decimal]:
        """What the Account's fills added to and took from each Asset."""
        if account_id not in self._balances:
            return {}
        return {
            asset: from_units(change, 2 * _DECIMAL_PLACES)
            for asset, change in self._balances[account_id].items()
        }

    def progress(self) -> Progress:
        self._raise_if_failed()
        return Progress(
            tape_end=self._writer.next_offset,
            matched_to=self._engine.matched_to,
            symbols={
                symbol: SymbolProgress(matched_to=matched_to, output_hash=f"{output_hash:016x}")
                for symbol, (matched_to, output_hash) in self._engine.progress.items()
            },
        )

    # Onto the Tape, then into the engines

    def _place(
        self, key: OrderKey, command: SubmitCommand, lookup_id: str | None
    ) -> SimulatedOrder:
        if self._lookup_ids.get(key, lookup_id) != lookup_id:
            raise ConflictError("the order was looked up after this submit was sent")
        if command.symbol not in self._symbols:
            raise OrderRejectedError(f"the Simulator does not trade {command.symbol}")
        if command.symbol not in self._synced_symbols:
            # It would match Market liquidity that may be long gone.
            raise OrderRejectedError(f"the Simulator has no current book for {command.symbol}")
        order = self._register(self._append_order(command), command)
        self._lookup_ids.pop(key, None)
        return order

    def _append_order(self, command: OrderCommand) -> int:
        return self._append(time.time_ns(), *encode_order_command(command))

    def _append(self, timestamp_ns: int, record_type: int, payload: bytes) -> int:
        self._raise_if_failed()
        # The wall clock may step backwards but the Tape may not.
        previous = self._writer.last_timestamp_ns
        timestamp_ns = timestamp_ns if previous is None else max(timestamp_ns, previous)
        try:
            offset = self._writer.append(timestamp_ns, record_type, payload)
        except OSError as error:
            self._fail(error)
            raise SimulatorStoppedError from error
        if self._tape_id is None:
            self._tape_id = timestamp_ns
        if not self._unmatched:
            asyncio.get_running_loop().call_soon(self._commit)
        self._unmatched.append((offset, timestamp_ns, int(record_type), payload))
        return offset

    def _commit(self) -> None:
        """Fsync what was appended since the last commit, then let the engine match it."""
        records, self._unmatched = self._unmatched, []
        try:
            self._writer.sync()
            for record in records:
                self._engine.push(*record)
        except Exception as error:
            self._fail(error)

    async def _committed(self) -> None:
        # An append schedules its commit at once, so by the next turn of the loop it has run.
        await asyncio.sleep(0)
        self._raise_if_failed()

    def _raise_if_failed(self) -> None:
        if self._failure.done():
            raise SimulatorStoppedError from self._failure.exception()

    def _fail(self, error: Exception) -> None:
        if not self._failure.done():
            self._failure.set_exception(error)

    # Out of the engine

    def _on_wake(self, wake_reader: int) -> None:
        os.read(wake_reader, 4096)
        try:
            self._take_engine_events()
        except Exception as error:
            self._fail(error)

    def _take_engine_events(self) -> None:
        for offset, timestamp_ns, event in self._engine.take_events():
            match event:
                case OrderFilled():
                    self._record_fill(offset, timestamp_ns, event)
                case OrderCanceled():
                    self._record_end(offset, event.order_id, OrderState.CANCELED)
                case OrderExpired():
                    self._record_end(offset, event.order_id, OrderState.EXPIRED)
                case OrderRejected():
                    # The API checks orders before they reach the Tape, so this is a bug there.
                    logger.error("The engine rejected an acknowledged order: %s", event)

    def _register(self, order_id: int, command: SubmitCommand) -> SimulatedOrder:
        key = (command.account_id, command.venue_client_order_id)
        order = SimulatedOrder(order_id, command)
        self._orders[key] = order
        self._open_orders[order_id] = key
        return order

    def _record_fill(self, offset: int, timestamp_ns: int, fill: OrderFilled) -> None:
        key = self._open_orders[fill.order_id]
        order = self._orders[key]
        self._orders[key] = replace(order, filled=order.filled + fill.quantity)
        if fill.remaining == 0:
            del self._open_orders[fill.order_id]

        account_id, venue_client_order_id = key
        base_asset = fill.symbol.removesuffix(QUOTE_ASSET)
        sign = 1 if order.command.side is Side.BUY else -1
        changes = self._balances[account_id]
        changes[base_asset] += sign * fill.quantity * 10**_DECIMAL_PLACES
        changes[QUOTE_ASSET] -= sign * fill.quantity * fill.price
        self._publish(
            offset,
            FillUpdate(
                account_id=account_id,
                venue_client_order_id=venue_client_order_id,
                fill_id=f"{fill.fill_id.tape_offset}-{fill.fill_id.index}",
                price=from_units(fill.price),
                quantity=from_units(fill.quantity),
                fee=Decimal(0),
                fee_asset=QUOTE_ASSET,
                filled_at=_EPOCH + timedelta(microseconds=timestamp_ns // 1000),
            ),
        )

    def _record_end(
        self,
        offset: int,
        order_id: int,
        ended_as: Literal[OrderState.CANCELED, OrderState.EXPIRED],
    ) -> None:
        key = self._open_orders.pop(order_id)
        self._orders[key] = replace(self._orders[key], ended_as=ended_as)
        account_id, venue_client_order_id = key
        update = CancelUpdate if ended_as is OrderState.CANCELED else ExpireUpdate
        self._publish(
            offset, update(account_id=account_id, venue_client_order_id=venue_client_order_id)
        )

    def _publish(self, offset: int, update: OrderUpdate) -> None:
        if self._updates and self._updates[-1][0] == offset:
            self._updates[-1][1].append(update)
        else:
            self._updates.append((offset, [update]))
        self._has_updates.set()


def to_units(value: Decimal, what: str) -> int:
    """Return a price or quantity in units of 1e-8, or refuse an order that has it."""
    if not value.is_finite() or not 0 < value <= from_units(2**63 - 1):
        raise OrderRejectedError(f"the {what} is out of range")
    units = int(value.scaleb(_DECIMAL_PLACES))
    if from_units(units) != value:
        raise OrderRejectedError(f"the {what} has more than {_DECIMAL_PLACES} decimal places")
    return units


def from_units(units: int, decimal_places: int = _DECIMAL_PLACES) -> Decimal:
    # Unlike arithmetic, construction never rounds to the context's precision.
    sign, digits, _ = Decimal(units).as_tuple()
    return Decimal((sign, digits, -decimal_places))


def _has_quote_asset(symbol: str) -> bool:
    return symbol.endswith(QUOTE_ASSET) and symbol != QUOTE_ASSET


@contextmanager
def _pipe() -> Iterator[tuple[int, int]]:
    reader, writer = os.pipe()
    try:
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)
        yield reader, writer
    finally:
        os.close(reader)
        os.close(writer)
