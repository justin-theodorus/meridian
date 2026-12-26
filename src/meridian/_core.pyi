"""Meridian native module."""

from collections.abc import Iterator, Sequence, Set
import enum
import os

import meridian.tape._format


def add(a: int, b: int) -> int:
    """Add two integers."""

class TapeCorruptError(meridian.tape._format.TapeCorruptError):
    pass

class TapeReader:
    """
    Stream a Tape directory's records through the C++ reader the engine uses, as (offset, timestamp_ns, record_type, payload) tuples.

    Returns the records meridian.tape.read_tape returns, seeks the same way and stops at a torn tail in the same place.
    """

    def __init__(self, directory: str | os.PathLike[str], *, from_offset: int | None = None, from_timestamp_ns: int | None = None) -> None: ...

    def __iter__(self) -> TapeReader: ...

    def __next__(self) -> tuple[int, int, int, bytes]: ...

class Side(enum.Enum):
    BUY = 0

    SELL = 1

class QueueModel(enum.Enum):
    """
    How a price level that shrinks without a trade moves the Queue estimates there.
    """

    PROPORTIONAL = 0
    """The estimates shrink in proportion to the level."""

    PESSIMISTIC = 1
    """Only trades move the estimates."""

class TimeInForce(enum.Enum):
    """What happens to the part of an order that cannot fill on arrival."""

    GTC = 0
    """It rests until it fills or is canceled."""

    IOC = 1
    """It expires."""

class RejectReason(enum.Enum):
    """Why the engine rejected an order command."""

    PRICE_NOT_POSITIVE = 0

    QUANTITY_NOT_POSITIVE = 1

    MARKET_ORDER_MUST_BE_IOC = 2
    """A market order has no price to rest at."""

    ORDER_NOT_OPEN = 3
    """The order to cancel finished before or never existed."""

class FeeRates:
    """
    What a fill costs, as a share of its value in units of 1e-8: 100_000 is 0.1 percent. An order pays taker for what fills on arrival and maker after that.
    """

    def __init__(self, *, maker: int = 0, taker: int = 0) -> None: ...

    @property
    def maker(self) -> int: ...

    @property
    def taker(self) -> int: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class SubmitOrder:
    """
    An order. A price of None makes it a market order, which must be IOC. Price and quantity are in units of 1e-8.
    """

    def __init__(self, *, symbol: str, side: Side, price: int | None, quantity: int, time_in_force: TimeInForce = TimeInForce.GTC) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def side(self) -> Side: ...

    @property
    def price(self) -> int | None: ...

    @property
    def quantity(self) -> int: ...

    @property
    def time_in_force(self) -> TimeInForce: ...

    def __repr__(self) -> str: ...

class CancelOrder:
    """Takes what is left of a resting order out of the book."""

    def __init__(self, *, symbol: str, order_id: int) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def order_id(self) -> int: ...

    def __repr__(self) -> str: ...

class PriceLevel:
    """
    Market liquidity at one price. size is the absolute size resting there; zero removes the level. Price and size are in units of 1e-8.
    """

    def __init__(self, *, side: Side, price: int, size: int) -> None: ...

    @property
    def side(self) -> Side: ...

    @property
    def price(self) -> int: ...

    @property
    def size(self) -> int: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class BookSnapshot:
    """
    The whole of a symbol's Market liquidity, replacing whatever was known before.
    """

    def __init__(self, *, symbol: str, levels: Sequence[PriceLevel]) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def levels(self) -> list[PriceLevel]: ...

    def __repr__(self) -> str: ...

class BookUpdate:
    """The levels of a symbol's Market liquidity that changed."""

    def __init__(self, *, symbol: str, levels: Sequence[PriceLevel]) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def levels(self) -> list[PriceLevel]: ...

    def __repr__(self) -> str: ...

class Trade:
    """
    A trade the Venue reported. Submit it before the update that shows it. Price and size are in units of 1e-8.
    """

    def __init__(self, *, symbol: str, aggressor: Side, price: int, size: int) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def aggressor(self) -> Side: ...

    @property
    def price(self) -> int: ...

    @property
    def size(self) -> int: ...

    def __repr__(self) -> str: ...

class Command:
    """One engine input. Every command needs its own, increasing Tape offset."""

    def __init__(self, tape_offset: int, action: SubmitOrder | BookSnapshot | BookUpdate | Trade | CancelOrder) -> None: ...

    @property
    def tape_offset(self) -> int: ...

    @property
    def action(self) -> SubmitOrder | BookSnapshot | BookUpdate | Trade | CancelOrder: ...

    def __repr__(self) -> str: ...

class FillId:
    """
    Identifies a fill by the Tape offset of the command that caused it and its position among that command's fills. Stable across replays.
    """

    def __init__(self, tape_offset: int, index: int) -> None: ...

    @property
    def tape_offset(self) -> int: ...

    @property
    def index(self) -> int: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class OrderAccepted:
    """
    An order was valid and matched. Its ID is its submit's Tape offset. price is None for a market order. queue_model is the run's.
    """

    @property
    def order_id(self) -> int: ...

    @property
    def symbol(self) -> str: ...

    @property
    def side(self) -> Side: ...

    @property
    def price(self) -> int | None: ...

    @property
    def quantity(self) -> int: ...

    @property
    def time_in_force(self) -> TimeInForce: ...

    @property
    def queue_model(self) -> QueueModel: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class OrderFilled:
    """
    One order's side of a match. remaining is what the order still has open. fee is in units of 1e-8 of the symbol's Quote asset.
    """

    def __init__(self, *, fill_id: FillId, order_id: int, symbol: str, side: Side, price: int, quantity: int, remaining: int, fee: int = 0) -> None: ...

    @property
    def fill_id(self) -> FillId: ...

    @property
    def order_id(self) -> int: ...

    @property
    def symbol(self) -> str: ...

    @property
    def side(self) -> Side: ...

    @property
    def price(self) -> int: ...

    @property
    def quantity(self) -> int: ...

    @property
    def remaining(self) -> int: ...

    @property
    def fee(self) -> int: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class TopOfBookChanged:
    """
    The best bid or ask of a symbol's Market liquidity changed its price or size. A side without Market liquidity is None.
    """

    def __init__(self, *, symbol: str, bid: PriceLevel | None, ask: PriceLevel | None) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def bid(self) -> PriceLevel | None: ...

    @property
    def ask(self) -> PriceLevel | None: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class OrderCanceled:
    """An order left the book on request. remaining is what was still open."""

    @property
    def order_id(self) -> int: ...

    @property
    def symbol(self) -> str: ...

    @property
    def remaining(self) -> int: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class CancelRejected:
    """The order was not canceled. order_id is that order's."""

    @property
    def order_id(self) -> int: ...

    @property
    def symbol(self) -> str: ...

    @property
    def reason(self) -> RejectReason: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class OrderExpired:
    """
    What an IOC order could not fill on arrival ended. remaining is how much that was, never zero.
    """

    @property
    def order_id(self) -> int: ...

    @property
    def symbol(self) -> str: ...

    @property
    def remaining(self) -> int: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class OrderRejected:
    """An invalid submit, which did nothing. order_id is its Tape offset."""

    @property
    def order_id(self) -> int: ...

    @property
    def symbol(self) -> str: ...

    @property
    def reason(self) -> RejectReason: ...

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class EventBatch:
    """
    The events one command caused, in order. Each becomes a Python object only when it is read.
    """

    def __len__(self) -> int: ...

    def __getitem__(self, index: int) -> OrderAccepted | OrderFilled | TopOfBookChanged | OrderCanceled | CancelRejected | OrderExpired | OrderRejected: ...

    def __iter__(self) -> Iterator[OrderAccepted | OrderFilled | TopOfBookChanged | OrderCanceled | CancelRejected | OrderExpired | OrderRejected]: ...

class LockstepUpdate:
    """What one Tape record did that the strategy has to react to."""

    @property
    def timestamp_ns(self) -> int: ...

    @property
    def fills(self) -> list[OrderFilled]: ...

    @property
    def tick(self) -> Trade | TopOfBookChanged | None:
        """
        None when the record only filled orders and its kind is not subscribed to.
        """

class LockstepReplay:
    """
    Replays a Tape range through an engine one strategy trades on, on one thread, and stops only at records the strategy has to react to.

    Records and orders share one numbering, so an order ID here is not a Tape offset.
    """

    def __init__(self, directory: str | os.PathLike[str], symbols: Set[str], *, trades: bool = True, top_of_book: bool = True, from_offset: int | None = None, from_timestamp_ns: int | None = None, until_offset: int | None = None, until_timestamp_ns: int | None = None, queue_model: QueueModel = ..., fee_rates: FeeRates = ...) -> None: ...

    def advance(self, deadline_ns: int) -> LockstepUpdate | None:
        """
        Process records up to and including the next one the strategy has to react to.

        Returns None when only records stamped at or after the deadline are left, or none.
        """

    def submit(self, order: SubmitOrder) -> EventBatch:
        """
        Submit an order right after the last processed record and return its events, which for an invalid order is a rejection.

        Raises ValueError when the symbol is not replayed or its book is out of sync.
        """

    def is_synced(self, symbol: str) -> bool:
        """
        False before the symbol's first snapshot and from a Gap to the next one.
        """

    def book_timestamp_ns(self, symbol: str) -> int:
        """When the symbol's book was last updated, or 0 before that."""

    def top_of_book(self, symbol: str) -> TopOfBookChanged:
        """
        The best bid and ask as last known, also while the book is out of sync.
        """

    @property
    def next_timestamp_ns(self) -> int | None:
        """The timestamp of the next record, or None once the range is through."""

    @property
    def last_tape_offset(self) -> int:
        """The Tape offset of the last processed record, warm-up included."""

    @property
    def last_timestamp_ns(self) -> int:
        """The timestamp of the last processed record, warm-up included."""

    @property
    def record_count(self) -> int:
        """Market records processed inside the range, so without the warm-up."""

    @property
    def gap_count(self) -> int:
        """Gaps inside the range."""

    @property
    def tape_hash(self) -> int:
        """
        Hash of the replayed symbols' records, final once the range is through.
        """

    @property
    def output_hash(self) -> int:
        """The engine's output hash, final once the range is through."""

class Engine:
    """
    The Simulator's matching core, with one book per symbol. The same commands always produce the same events and output hash.
    """

    def __init__(self, queue_model: QueueModel = ..., fee_rates: FeeRates = ...) -> None:
        """Raises ValueError for a fee rate below 0 or above 1."""

    def process(self, command: Command) -> EventBatch:
        """
        Apply one command and return the events it caused.

        An invalid order command gets a rejection. Raises ValueError, leaving the engine unchanged, for an invalid market event or a Tape offset that does not increase.
        """

    @property
    def output_hash(self) -> int:
        """Hash of every event emitted so far, in order. Equal on every platform."""

class LiveEngine:
    """
    The live Simulator's engines, one per symbol on its own thread, each fed Tape records through a lock-free ring.

    Starts by replaying the Tape in directory, which repeats every event it ever emitted. Append each record to the Tape before pushing it. Call it from one thread.
    """

    def __init__(self, directory: str | os.PathLike[str], wake_fd: int) -> None:
        """
        wake_fd is a non-blocking file descriptor that gets a byte whenever take_events has something new. Keep it open until stop() returns.
        """

    @property
    def recovered_orders(self) -> list[tuple[int, int, bytes]]:
        """
        The order commands found on the Tape, as (offset, record_type, payload).
        """

    @property
    def queue_model(self) -> QueueModel:
        """The Queue model the Tape names in its first record, or PROPORTIONAL."""

    def push(self, offset: int, timestamp_ns: int, record_type: int, payload: bytes) -> None:
        """
        Hand the record after the last one on the Tape to its symbol's engine, waiting while that engine's ring is full.
        """

    def take_events(self) -> list[tuple[int, int, OrderAccepted | OrderFilled | OrderCanceled | CancelRejected | OrderExpired | OrderRejected]]:
        """
        Everything that happened to orders since the last call, as (offset, timestamp_ns, event) with the offset and timestamp of the record that caused it.

        In Tape order across all symbols, so an event waits until every engine has matched the records before it. Raises the failure that stopped an engine, if one did.
        """

    def top_of_book(self, symbol: str) -> TopOfBookChanged:
        """
        The best bid and ask of Market liquidity as last known, both None before there are any.
        """

    @property
    def matched_to(self) -> int:
        """
        The Tape offset below which every record is matched, whatever its symbol.
        """

    @property
    def progress(self) -> dict[str, tuple[int, int]]:
        """
        For each symbol that has had a record, the Tape offset below which every record of it is matched, and the hash of every event its engine emitted.
        """

    def stop(self) -> None:
        """Process what was pushed and end the threads. Safe to repeat."""
