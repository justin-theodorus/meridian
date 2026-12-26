"""What the recorder writes to the Tape, with no sockets involved."""

import fcntl
import logging
import os
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Self

from meridian.marketdata import (
    BinanceMessageError,
    BinanceNormalizer,
    BookSnapshot,
    BookUpdate,
    Gap,
    MarketEvent,
    MarketRecord,
    RawMessage,
    RawSnapshot,
    decode_market_record,
    encode_market_record,
    received_book_sequence,
)
from meridian.tape import TapeWriter, read_tape, tape_segments

logger = logging.getLogger(__name__)

_LOCK_NAME = ".recorder.lock"


class Recording:
    """Writes each raw message and its normalized events to the Tape.

    Opening an existing Tape continues it: the first update after a restart is checked against the
    last one on the Tape, so whatever was missed while the recorder was down becomes a Gap.
    """

    def __init__(self, writer: TapeWriter, symbols: Collection[str]) -> None:
        self._writer = writer
        self._symbols = tuple(symbols)
        self._normalizer = BinanceNormalizer()

    @classmethod
    @contextmanager
    def open(cls, directory: Path, symbols: Collection[str]) -> Iterator[Self]:
        """Open the Tape for recording, holding it against a second recorder until closed."""
        directory.mkdir(parents=True, exist_ok=True)
        with _exclusive(directory), TapeWriter(directory) as writer:
            recording = cls(writer, symbols)
            resume_after = last_received_sequences(directory, symbols)
            recording._normalizer = BinanceNormalizer(resume_after)
            logger.info(
                "Recording at Tape offset %d, resuming after %s", writer.next_offset, resume_after
            )
            yield recording

    def on_message(self, raw: bytes, receive_ts_ns: int) -> None:
        self._record(
            RawMessage(receive_ts_ns, raw),
            lambda: self._normalizer.on_message(raw, receive_ts_ns),
        )

    def on_snapshot(self, symbol: str, raw: bytes, receive_ts_ns: int) -> bool:
        """Record a REST depth snapshot and return whether it resynced the book."""
        return self._record(
            RawSnapshot(symbol, receive_ts_ns, raw),
            lambda: self._normalizer.on_snapshot(symbol, raw, receive_ts_ns),
        )

    def symbols_to_resync(self) -> tuple[str, ...]:
        """Symbols whose book needs a REST snapshot, and can use one now."""
        return tuple(s for s in self._symbols if self._normalizer.ready_for_snapshot(s))

    def sync_if_due(self) -> None:
        self._writer.sync_if_due()

    def _record(
        self, raw: RawMessage | RawSnapshot, normalize: Callable[[], tuple[MarketEvent, ...]]
    ) -> bool:
        """Append the normalized events, then the raw message, and return whether there were any.

        Raw goes last. If a crash cut the Tape between a raw message and the Gap it revealed,
        resuming after that message would lose the Gap.
        """
        encoded_raw = encode_market_record(raw)
        try:
            events = normalize()
            encoded_events = [encode_market_record(event) for event in events]
        except BinanceMessageError as error:
            logger.warning("Kept a message only as raw: %s", error)
            events, encoded_events = (), []
        except Exception:
            self._append(raw.receive_ts_ns, *encoded_raw)
            raise
        for event in events:
            if isinstance(event, Gap):
                logger.warning(
                    "Gap in %s: Venue sequences %d to %d",
                    event.symbol,
                    event.first_venue_sequence,
                    event.last_venue_sequence,
                )
        for record_type, payload in (*encoded_events, encoded_raw):
            self._append(raw.receive_ts_ns, record_type, payload)
        return bool(events)

    def _append(self, receive_ts_ns: int, record_type: int, payload: bytes) -> None:
        # The wall clock may step backwards but the Tape may not; the payload keeps the real time.
        previous = self._writer.last_timestamp_ns
        timestamp_ns = receive_ts_ns if previous is None else max(receive_ts_ns, previous)
        self._writer.append(timestamp_ns, record_type, payload)


def last_received_sequences(directory: Path, symbols: Collection[str]) -> dict[str, int]:
    """Return the last book Venue sequence on the Tape for each symbol that has one.

    Reads back from the newest segment only as far as it takes to find every symbol.
    """
    found: dict[str, int] = {}
    end: int | None = None
    for segment in reversed(tape_segments(directory)):
        in_segment: dict[str, int] = {}
        for record in read_tape(directory, from_offset=segment.first_offset):
            if end is not None and record.offset >= end:
                break
            received = _book_sequence(decode_market_record(record.record_type, record.payload))
            if received is not None:
                symbol, sequence = received
                in_segment[symbol] = max(sequence, in_segment.get(symbol, 0))
        found = in_segment | found
        if found.keys() >= set(symbols):
            break
        end = segment.first_offset
    return {symbol: found[symbol] for symbol in symbols if symbol in found}


def _book_sequence(record: MarketRecord) -> tuple[str, int] | None:
    match record:
        case RawMessage(body=body):
            return received_book_sequence(body)
        case BookUpdate() | Gap():
            return record.symbol, record.last_venue_sequence
        case BookSnapshot():
            return record.symbol, record.venue_sequence
        case _:
            return None


@contextmanager
def _exclusive(directory: Path) -> Iterator[None]:
    """Hold the directory's lock; two writers on one Tape would interleave and corrupt it."""
    fd = os.open(directory / _LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"another recorder is writing to {directory}") from error
        yield
    finally:
        os.close(fd)
