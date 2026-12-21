"""Normalized market events, the same for every Venue.

Prices and sizes are exact decimals and timestamps are nanoseconds since the Unix epoch, matching
the Tape. Each event keeps the grouping of the Venue message it came from, so a book update with
several levels is applied as one unit.
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class Side(StrEnum):
    """A book level's side (bids are BUY), or a trade's aggressor side."""

    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True, slots=True)
class PriceLevel:
    side: Side
    price: Decimal
    size: Decimal
    """Absolute resting size at the price; zero removes the level."""


@dataclass(frozen=True, slots=True)
class BookSnapshot:
    """The whole book as of one Venue sequence, replacing any earlier book for the symbol.

    It has no exchange timestamp because a REST snapshot may carry none, as Binance's does not.
    """

    symbol: str
    receive_ts_ns: int
    venue_sequence: int
    levels: tuple[PriceLevel, ...]


@dataclass(frozen=True, slots=True)
class BookUpdate:
    """Changed levels covering Venue sequences first through last, inclusive."""

    symbol: str
    exchange_ts_ns: int
    receive_ts_ns: int
    first_venue_sequence: int
    last_venue_sequence: int
    levels: tuple[PriceLevel, ...]


@dataclass(frozen=True, slots=True)
class Trade:
    symbol: str
    exchange_ts_ns: int
    receive_ts_ns: int
    venue_sequence: int
    side: Side
    price: Decimal
    size: Decimal


@dataclass(frozen=True, slots=True)
class Gap:
    """Book Venue sequences first through last, inclusive, that were never received."""

    symbol: str
    receive_ts_ns: int
    first_venue_sequence: int
    last_venue_sequence: int


type MarketEvent = BookSnapshot | BookUpdate | Trade | Gap
