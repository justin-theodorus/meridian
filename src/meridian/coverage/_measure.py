"""Finds the complete ranges and Gaps of a Tape, per symbol and UTC day.

A symbol's book is complete from a snapshot on, as long as updates follow without a Gap. A Gap
shows only when the next update arrives, so what it breaks is incomplete from the last update before
it until the next snapshot. Times are the Tape's own, which also order it and seek in it.

Only the book is judged. Lost trades leave no Gap of their own.
"""

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta

from meridian.marketdata import Gap, MarketRecordType, decode_market_record, market_record_symbol
from meridian.tape import read_tape

_HOUR_NS = 3600 * 10**9
_DAY_NS = 24 * _HOUR_NS
_EPOCH = date(1970, 1, 1)
# As old as a Backtest lets a book get. Binance updates a book every 100 ms.
_MAX_QUIET_NS = 5 * 10**9

_NAMES_ITS_SYMBOL = frozenset(MarketRecordType) - {MarketRecordType.BINANCE_RAW_MESSAGE}


@dataclass(frozen=True, slots=True)
class TimeRange:
    start_ns: int
    end_ns: int
    """Excluded."""

    @property
    def duration_ns(self) -> int:
        return self.end_ns - self.start_ns


@dataclass(frozen=True, slots=True)
class RecordedGap:
    first_venue_sequence: int
    last_venue_sequence: int
    last_book_ns: int
    """When the book was last known before the Gap."""
    resynced_ns: int | None
    """When a snapshot brought the book back, or None if none has."""


@dataclass(frozen=True, slots=True)
class SymbolDay:
    symbol: str
    day: date
    """In UTC."""
    recorded: TimeRange
    """The part of the day between the symbol's first and last record, downtime included."""
    complete: tuple[TimeRange, ...]
    gaps: tuple[RecordedGap, ...]
    """Every Gap whose incomplete time touches this day, so one over midnight is on both days."""
    recorded_hours: int
    """Clock hours that `recorded` touches."""
    covered_hours: int
    """Those with no unrecovered Gap: the book was complete when the hour, or the Tape, ended."""

    @property
    def start_ns(self) -> int:
        """Midnight, which can be before the first record."""
        return (self.day - _EPOCH).days * _DAY_NS

    @property
    def complete_ns(self) -> int:
        return sum(each.duration_ns for each in self.complete)

    @property
    def complete_share(self) -> float:
        return self.complete_ns / self.recorded.duration_ns


def measure_coverage(directory: str | os.PathLike[str]) -> list[SymbolDay]:
    """Read a whole Tape and return each symbol's days in order. The recorder may be writing it."""
    books: dict[str, _Book] = {}
    for record in read_tape(directory):
        if record.record_type not in _NAMES_ITS_SYMBOL:
            continue
        symbol = market_record_symbol(record.payload)
        if symbol not in books:
            books[symbol] = _Book(record.timestamp_ns)
        books[symbol].follow(record.record_type, record.timestamp_ns, record.payload)
    return [day for symbol in sorted(books) for day in _days(symbol, books[symbol])]


@dataclass(slots=True)
class _Book:
    """Follows one symbol's records in Tape order."""

    first_ns: int
    last_ns: int = field(init=False)
    last_book_ns: int = field(init=False)
    complete_since_ns: int | None = None
    complete: list[TimeRange] = field(default_factory=list)
    gaps: list[RecordedGap] = field(default_factory=list)
    unrecovered: list[Gap] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.last_ns = self.last_book_ns = self.first_ns

    def follow(self, record_type: int, timestamp_ns: int, payload: bytes) -> None:
        self.last_ns = timestamp_ns
        match record_type:
            case MarketRecordType.BOOK_UPDATE if self.complete_since_ns is not None:
                self.last_book_ns = timestamp_ns
            case MarketRecordType.BOOK_SNAPSHOT:
                self._resync(timestamp_ns)
            case MarketRecordType.GAP:
                self._break_off(self.last_book_ns)
                gap = decode_market_record(record_type, payload)
                assert isinstance(gap, Gap)
                self.unrecovered.append(gap)

    def finish(self) -> TimeRange:
        """Close what is still open and return the time from the first record to the last."""
        end_ns = self.last_ns + 1
        is_quiet = end_ns - self.last_book_ns > _MAX_QUIET_NS
        self._break_off(self.last_book_ns if is_quiet else end_ns)
        self._settle_gaps(None)
        return TimeRange(self.first_ns, end_ns)

    def _resync(self, timestamp_ns: int) -> None:
        # A restarted recorder that missed no update leaves no Gap, but holds updates back until
        # its snapshot.
        if timestamp_ns - self.last_book_ns > _MAX_QUIET_NS:
            self._break_off(self.last_book_ns)
        if self.complete_since_ns is None:
            self.complete_since_ns = timestamp_ns
        self._settle_gaps(timestamp_ns)
        self.last_book_ns = timestamp_ns

    def _break_off(self, end_ns: int) -> None:
        if self.complete_since_ns is not None and self.complete_since_ns < end_ns:
            self.complete.append(TimeRange(self.complete_since_ns, end_ns))
        self.complete_since_ns = None

    def _settle_gaps(self, resynced_ns: int | None) -> None:
        self.gaps += [
            RecordedGap(
                gap.first_venue_sequence, gap.last_venue_sequence, self.last_book_ns, resynced_ns
            )
            for gap in self.unrecovered
        ]
        self.unrecovered.clear()


def _days(symbol: str, book: _Book) -> Iterator[SymbolDay]:
    recorded = book.finish()
    for day_ns in _starts(recorded, _DAY_NS):
        day = _overlap(recorded, TimeRange(day_ns, day_ns + _DAY_NS))
        hour_ends = [min(hour + _HOUR_NS, day.end_ns) for hour in _starts(day, _HOUR_NS)]
        clipped = (_overlap(each, day) for each in book.complete)
        yield SymbolDay(
            symbol=symbol,
            day=_EPOCH + timedelta(days=day_ns // _DAY_NS),
            recorded=day,
            complete=tuple(each for each in clipped if each.duration_ns > 0),
            gaps=tuple(
                gap
                for gap in book.gaps
                if gap.last_book_ns < day.end_ns
                and (gap.resynced_ns is None or gap.resynced_ns > day.start_ns)
            ),
            recorded_hours=len(hour_ends),
            covered_hours=sum(
                any(each.start_ns < end <= each.end_ns for each in book.complete)
                for end in hour_ends
            ),
        )


def _starts(time: TimeRange, step_ns: int) -> range:
    """The starts of the days or hours that the range touches."""
    return range(time.start_ns // step_ns * step_ns, time.end_ns, step_ns)


def _overlap(one: TimeRange, other: TimeRange) -> TimeRange:
    """What both ranges cover; its duration is not positive if they are apart."""
    return TimeRange(max(one.start_ns, other.start_ns), min(one.end_ns, other.end_ns))
