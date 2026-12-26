"""Writes a downloaded Tardis day onto a Tape, the way the live recorder writes a live one.

Each day becomes a Tape of its own, because a Tape only moves forward in time and the live
recorder's is already past any day imported here. The Tape is built under a temporary name and
renamed once complete, so a day is imported either wholly or not at all.
"""

import fcntl
import gzip
import json
import logging
import shutil
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from meridian.recorder import Recording
from meridian.tape import TapeWriter
from meridian.tardis._api import SYMBOLS, TARDIS_API_URL, TardisError, download_day

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SNAPSHOT_STREAM = b"@depthSnapshot"
_STREAM_NAME_BYTES = 100
_DISCONNECT = b'{"tardisType":"disconnect"'
# An interrupted import starts over, so small fsync batches would protect nothing.
_SYNC_EVERY_RECORDS = 1_000_000
_SYNC_EVERY_SECONDS = 60.0

logger = logging.getLogger(__name__)


def import_day(day: date, data_directory: Path, *, api_url: str = TARDIS_API_URL) -> Path:
    """Download day and write it onto its Tape, unless that Tape exists. Returns the Tape's path."""
    if day.day != 1:
        raise TardisError(f"{day} is not free: only the first day of a month is")
    if datetime.now(UTC).date() <= day:
        raise TardisError(f"{day} is not over yet in UTC")
    downloads = data_directory / "tardis" / "binance" / day.isoformat()
    tape = data_directory / "tapes" / "tardis-binance" / day.isoformat()
    tape.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive(tape.with_suffix(".lock")):
        if tape.exists():
            logger.info("%s is already imported at %s", day, tape)
            return tape
        slices = download_day(day, downloads, api_url=api_url)
        partial = tape.with_suffix(".partial")
        if partial.exists():
            shutil.rmtree(partial)
        _write_tape(slices, partial)
        partial.rename(tape)
    logger.info("Imported %s to %s", day, tape)
    return tape


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """Hold a lock on path, so two imports of one day never write the same files."""
    with path.open("w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise TardisError(f"Another import holds {path}") from error
        yield


def _write_tape(slices: Sequence[Path], directory: Path) -> None:
    with TapeWriter(
        directory,
        sync_every_records=_SYNC_EVERY_RECORDS,
        sync_every_seconds=_SYNC_EVERY_SECONDS,
    ) as writer:
        recording = Recording(writer, SYMBOLS)
        for path in slices:
            for receive_ts_ns, message in _messages(path):
                try:
                    _record(recording, message, receive_ts_ns)
                except ValueError as error:
                    raise TardisError(f"{path} holds a bad message: {error}") from error
            logger.info("Wrote %s; the Tape holds %d records", path.name, writer.next_offset)
        if writer.next_offset == 0:
            raise TardisError(f"{slices[0].parent} holds no messages")
    for symbol in recording.symbols_to_resync():
        logger.warning("%s ends the day without a usable book snapshot", symbol)


def _record(recording: Recording, message: bytes, receive_ts_ns: int) -> None:
    if _SNAPSHOT_STREAM in message[:_STREAM_NAME_BYTES]:
        symbol, snapshot = _unwrap_snapshot(message)
        recording.on_snapshot(symbol, snapshot, receive_ts_ns)
    else:
        recording.on_message(message, receive_ts_ns)


def _unwrap_snapshot(message: bytes) -> tuple[str, bytes]:
    """Take the symbol and REST response out of the stream envelope that Tardis stores it in."""
    try:
        envelope = json.loads(message)
        symbol = envelope["stream"].partition("@")[0].upper()
        return symbol, json.dumps(envelope["data"], separators=(",", ":")).encode()
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"not a Tardis depth snapshot: {error!r}") from error


def _messages(path: Path) -> Iterator[tuple[int, bytes]]:
    """Yield each message of a slice with its receive timestamp in nanoseconds."""
    # gzip reads an empty file as no lines, but even an empty slice compresses to some bytes.
    if path.stat().st_size == 0:
        raise TardisError(f"{path} is damaged; delete it to download it again: it is empty")
    try:
        with gzip.open(path) as lines:
            for line in lines:
                stamp, _, message = line.rstrip(b"\r\n").partition(b" ")
                # Tardis marks a disconnect with an empty line, or from 2027-02-01 with a message.
                # Missed book updates show as a Gap in the Venue sequences without it.
                if stamp and not message.startswith(_DISCONNECT):
                    yield _timestamp_ns(stamp, path), message
    except (EOFError, zlib.error, gzip.BadGzipFile) as error:
        raise TardisError(f"{path} is damaged; delete it to download it again: {error}") from error


def _timestamp_ns(stamp: bytes, path: Path) -> int:
    """Parse an ISO 8601 UTC timestamp, whose 100 ns digits datetime would drop."""
    try:
        seconds, _, fraction = stamp.decode().removesuffix("Z").partition(".")
        whole = datetime.fromisoformat(seconds).replace(tzinfo=UTC) - _EPOCH
        return whole // timedelta(seconds=1) * 1_000_000_000 + int(fraction.ljust(9, "0"))
    except ValueError as error:
        raise TardisError(f"{path}: {stamp!r} is not a Tardis timestamp") from error
