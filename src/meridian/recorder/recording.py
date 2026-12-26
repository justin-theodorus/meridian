"""What the recorder writes to the Tape, with no sockets involved."""

import fcntl
import logging
import os
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, Self

from meridian.marketdata import (
    BinanceMessageError,
    BinanceNormalizer,
    BookUpdate,
    Gap,
    MarketEvent,
    MarketRecord,
    RawMessage,
    RawSnapshot,
    decode_market_record,
    encode_market_record,
    received_venue_sequence,
)
from meridian.tape import TapeWriter, read_tape, tape_segments

logger = logging.getLogger(__name__)


class RecordingObserver(Protocol):
    """Told what a `Recording` has dealt with, to measure it."""

    def on_message(self) -> None:
        """A stream message is on the Tape, usable or not."""

    def on_events(self, events: Sequence[MarketEvent]) -> None:
        """What a message or snapshot was normalized to is on the Tape."""

    def on_disconnect(self) -> None:
        """The stream was lost or could not be opened, and will be tried again."""


class Recording:
    """Writes each raw message and its normalized events to the Tape.

    Opening an existing Tape continues it: the first update after a restart is checked against the
    last one on the Tape, so whatever was missed while the recorder was down becomes a Gap.
    """

    def __init__(
        self,
        writer: TapeWriter,
        symbols: Collection[str],
        observer: RecordingObserver | None = None,
    ) -> None:
        self._writer = writer
        self._symbols = tuple(symbols)
        self._observer = observer
        self._normalizer = BinanceNormalizer()

    @classmethod
    @contextmanager
    def open(
        cls,
        directory: Path,
        symbols: Collection[str],
        observer: RecordingObserver | None = None,
    ) -> Iterator[Self]:
        """Open the Tape for recording, holding it against a second recorder until closed."""
        with exclusive_tape(directory), TapeWriter(directory) as writer:
            recording = cls(writer, symbols, observer)
            resume_after = last_received_venue_sequences(directory, symbols)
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
        if self._observer is not None:
            self._observer.on_message()

    def on_snapshot(self, symbol: str, raw: bytes, receive_ts_ns: int) -> bool:
        """Record a REST depth snapshot and return whether it resynced the book."""
        return self._record(
            RawSnapshot(symbol, receive_ts_ns, raw),
            lambda: self._normalizer.on_snapshot(symbol, raw, receive_ts_ns),
        )

    def symbols_to_resync(self) -> tuple[str, ...]:
        """Symbols whose book needs a REST snapshot, and can use one now."""
        return tuple(s for s in self._symbols if self._normalizer.ready_for_snapshot(s))

    def on_disconnect(self) -> None:
        """Nothing to record: what was missed shows as a Gap in the next update."""
        if self._observer is not None:
            self._observer.on_disconnect()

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
        if self._observer is not None:
            self._observer.on_events(events)
        return bool(events)

    def _append(self, receive_ts_ns: int, record_type: int, payload: bytes) -> None:
        # The wall clock may step backwards but the Tape may not; the payload keeps the real time.
        previous = self._writer.last_timestamp_ns
        timestamp_ns = receive_ts_ns if previous is None else max(receive_ts_ns, previous)
        self._writer.append(timestamp_ns, record_type, payload)


def last_received_venue_sequences(directory: Path, symbols: Collection[str]) -> dict[str, int]:
    """Return the Venue sequence of the last book update on the Tape for each symbol that has one.

    Reads back from the newest segment only as far as it takes to find every symbol.
    """
    found: dict[str, int] = {}
    end: int | None = None
    for segment in reversed(tape_segments(directory)):
        in_segment: dict[str, int] = {}
        for record in read_tape(directory, from_offset=segment.first_offset):
            if end is not None and record.offset >= end:
                break
            received = _last_received(decode_market_record(record.record_type, record.payload))
            if received is not None:
                symbol, venue_sequence = received
                in_segment[symbol] = max(venue_sequence, in_segment.get(symbol, 0))
        found = in_segment | found
        if found.keys() >= set(symbols):
            break
        end = segment.first_offset
    return {symbol: found[symbol] for symbol in symbols if symbol in found}


def _last_received(record: MarketRecord) -> tuple[str, int] | None:
    # A snapshot does not count: updates it covers may never have been received.
    match record:
        case RawMessage(body=body):
            return received_venue_sequence(body)
        case BookUpdate() | Gap():
            return record.symbol, record.last_venue_sequence
        case _:
            return None


@contextmanager
def exclusive_tape(directory: Path) -> Iterator[None]:
    """Hold a lock file beside the Tape; two writers on one Tape would corrupt it."""
    fd = os.open(directory.with_name(f"{directory.name}.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"another process is writing to {directory}") from error
        yield
    finally:
        os.close(fd)
