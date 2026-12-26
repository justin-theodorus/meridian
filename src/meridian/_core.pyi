"""Meridian native module."""

from collections.abc import Iterator, Sequence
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

class SubmitOrder:
    """
    A limit order that rests until filled (GTC). Price and quantity are in units of 1e-8.
    """

    def __init__(self, *, symbol: str, side: Side, price: int, quantity: int) -> None: ...

    @property
    def symbol(self) -> str: ...

    @property
    def side(self) -> Side: ...

    @property
    def price(self) -> int: ...

    @property
    def quantity(self) -> int: ...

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

    def __init__(self, tape_offset: int, action: SubmitOrder | BookSnapshot | BookUpdate | Trade) -> None: ...

    @property
    def tape_offset(self) -> int: ...

    @property
    def action(self) -> SubmitOrder | BookSnapshot | BookUpdate | Trade: ...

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
    """An order entered the book. Its ID is its submit's Tape offset."""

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

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class OrderFilled:
    """
    One order's side of a match. remaining is what the order still has open.
    """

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

    def __repr__(self) -> str: ...

    def __eq__(self, other: object, /) -> bool: ...

    def __hash__(self) -> int: ...

class EventBatch:
    """
    The events one command caused, in order. Each becomes a Python object only when it is read.
    """

    def __len__(self) -> int: ...

    def __getitem__(self, index: int) -> OrderAccepted | OrderFilled: ...

    def __iter__(self) -> Iterator[OrderAccepted | OrderFilled]: ...

class Engine:
    """
    The Simulator's matching core, with one book per symbol. The same commands always produce the same events and output hash.
    """

    def __init__(self) -> None: ...

    def process(self, command: Command) -> EventBatch:
        """
        Apply one command and return the events it caused.

        Raises ValueError, leaving the engine unchanged, when the engine refuses the command.
        """

    @property
    def output_hash(self) -> int:
        """Hash of every event emitted so far, in order. Equal on every platform."""
