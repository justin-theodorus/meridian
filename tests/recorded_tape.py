"""Reading back and checking a Tape that a running recorder writes."""

import asyncio
from collections.abc import Callable
from pathlib import Path

from meridian.marketdata import (
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketRecord,
    RawMessage,
    decode_market_record,
)
from meridian.tape import read_tape

TIMEOUT_SECONDS = 20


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
    """Every update follows the book before it, except across a Gap and the snapshot after it.

    A Gap may start below the book when a snapshot covered updates that never arrived.
    """
    book: int | None = None
    for event in events:
        match event:
            case BookSnapshot(venue_sequence=sequence):
                book = sequence
            case Gap(first_venue_sequence=first):
                assert book is None or first <= book + 1
                book = None
            case BookUpdate(first_venue_sequence=first, last_venue_sequence=last):
                assert book is not None
                assert first <= book + 1 <= last
                book = last
