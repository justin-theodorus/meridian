import contextlib
import io
import logging
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Self

from meridian.tape._format import TapeRecord, encode
from meridian.tape._segments import (
    TapeSegment,
    compress_segment,
    fsync_directory,
    list_segments,
    remove_compression_leftovers,
    segment_path,
)
from meridian.tape.reader import scan, segment_records

DEFAULT_SEGMENT_BYTES = 64 * 1024 * 1024
DEFAULT_SYNC_EVERY_RECORDS = 1000
DEFAULT_SYNC_EVERY_SECONDS = 0.2

logger = logging.getLogger(__name__)


class TapeWriter:
    """Appends Tape records to a Tape directory, fsyncing them in batches.

    Records go to the active segment. Before a record would push it past `segment_bytes`, the
    segment is closed and compressed, and the record starts a new one. Timestamps never go
    backwards, which is what lets a reader seek by timestamp from the segment index.

    Opening an existing Tape keeps every record of the active segment up to the first
    incomplete or corrupt one, moves everything after it to a `<segment>.torn-*` sidecar, and
    continues from the next Tape offset.
    """

    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        segment_bytes: int = DEFAULT_SEGMENT_BYTES,
        sync_every_records: int = DEFAULT_SYNC_EVERY_RECORDS,
        sync_every_seconds: float = DEFAULT_SYNC_EVERY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if segment_bytes < 1:
            raise ValueError("segment_bytes must be at least 1")
        if sync_every_records < 1:
            raise ValueError("sync_every_records must be at least 1")
        if sync_every_seconds <= 0:
            raise ValueError("sync_every_seconds must be positive")
        self._directory = Path(directory)
        self._segment_bytes = segment_bytes
        self._sync_every_records = sync_every_records
        self._sync_every_seconds = sync_every_seconds
        self._clock = clock
        self._oldest_unsynced_at: float | None = None
        self._is_closed = False
        # None between a roll and the next append, or before the first one.
        self._file: BinaryIO | None = None
        self._segment_size = 0
        self._next_offset = 0
        self._last_timestamp_ns: int | None = None

        try:
            self._directory.mkdir()
        except FileExistsError:
            pass
        else:
            fsync_directory(self._directory.parent)
        remove_compression_leftovers(self._directory)
        try:
            self._recover(list_segments(self._directory))
        except BaseException:
            self._abandon()
            raise
        self._durable_offset = self._next_offset

    def _recover(self, segments: list[TapeSegment]) -> None:
        """Find where the Tape ends, quarantining and truncating any torn tail."""
        if not segments:
            return
        *_, last = segments
        if last.is_compressed:
            for record in segment_records(last, strict=True):
                self._next_offset = record.offset + 1
                self._last_timestamp_ns = record.timestamp_ns
            return
        file = last.path.open("r+b")
        try:
            end = self._recover_active(file, last)
        except BaseException:
            file.close()
            raise
        if end:
            self._file = file
            self._segment_size = end
            return
        # Nothing of it survived, so its name may not match the next record: start afresh.
        file.close()
        last.path.unlink()
        fsync_directory(self._directory)
        self._recover(segments[:-1])

    def _recover_active(self, file: io.BufferedRandom, segment: TapeSegment) -> int:
        """Truncate the active segment after its last whole record and return its new size."""
        end = 0
        for record, record_end in scan(file, segment, strict=False):
            self._next_offset = record.offset + 1
            self._last_timestamp_ns = record.timestamp_ns
            end = record_end
        torn_bytes = os.fstat(file.fileno()).st_size - end
        if torn_bytes:
            sidecar = _quarantine(file, segment.path, end)
            logger.warning(
                "Moved %d bytes from byte %d of %s to %s; the Tape continues at Tape offset %d",
                torn_bytes,
                end,
                segment.path,
                sidecar,
                self._next_offset,
            )
        file.truncate(end)
        file.seek(end)
        file.flush()
        os.fsync(file.fileno())
        return end

    @property
    def next_offset(self) -> int:
        """Tape offset the next appended record gets."""
        return self._next_offset

    @property
    def last_timestamp_ns(self) -> int | None:
        """Timestamp of the newest record, the earliest the next one may have; None if empty."""
        return self._last_timestamp_ns

    @property
    def durable_offset(self) -> int:
        """Every record with a Tape offset below this one has been fsynced."""
        return self._durable_offset

    def append(self, timestamp_ns: int, record_type: int, payload: bytes) -> int:
        """Append one record and return its Tape offset."""
        self._ensure_open()
        offset = self._next_offset
        data = encode(TapeRecord(offset, timestamp_ns, record_type, payload))
        if self._last_timestamp_ns is not None and timestamp_ns < self._last_timestamp_ns:
            raise ValueError(
                f"timestamp_ns {timestamp_ns} is before the previous record's "
                f"{self._last_timestamp_ns}"
            )
        try:
            if self._file is not None and self._segment_size + len(data) > self._segment_bytes:
                self._roll()
            if self._file is None:
                self._file = self._start_segment(offset, timestamp_ns)
            self._file.write(data)
        except BaseException:
            self._abandon()
            raise
        self._segment_size += len(data)
        self._next_offset = offset + 1
        self._last_timestamp_ns = timestamp_ns
        if self._oldest_unsynced_at is None:
            self._oldest_unsynced_at = self._clock()
        self.sync_if_due()
        return offset

    def _roll(self) -> None:
        """Close the active segment and compress it; the next append starts a new one."""
        assert self._file is not None
        self.sync()
        path = Path(self._file.name)
        self._file.close()
        self._file = None
        self._segment_size = 0
        compress_segment(path)

    def _start_segment(self, first_offset: int, first_timestamp_ns: int) -> BinaryIO:
        file = segment_path(self._directory, first_offset, first_timestamp_ns).open("xb")
        try:
            fsync_directory(self._directory)
        except BaseException:
            file.close()
            raise
        return file

    def sync_if_due(self) -> None:
        """Fsync once enough records are pending or the oldest has waited out the time window.

        Appends call this; call it from an idle timer too so the window holds between appends.
        """
        if self._oldest_unsynced_at is None:
            return
        pending = self._next_offset - self._durable_offset
        waited = self._clock() - self._oldest_unsynced_at
        if pending >= self._sync_every_records or waited >= self._sync_every_seconds:
            self.sync()

    def sync(self) -> None:
        """Flush and fsync every appended record."""
        self._ensure_open()
        if self._file is None:
            return
        try:
            self._file.flush()
            os.fsync(self._file.fileno())
        except BaseException:
            self._abandon()
            raise
        self._durable_offset = self._next_offset
        self._oldest_unsynced_at = None

    def _ensure_open(self) -> None:
        if self._is_closed:
            raise ValueError("TapeWriter is closed; reopen the Tape to recover and continue")

    def _abandon(self) -> None:
        """Stop writing after a failed write or fsync, leaving recovery to the next open.

        Appending past a write that may be partly on disk would bury good records behind a
        torn fragment, and a retried fsync can report success for pages the kernel dropped.
        """
        self._is_closed = True
        if self._file is None:
            return
        # The failure that brought us here is the one the caller needs to see.
        with contextlib.suppress(OSError):
            self._file.close()

    def close(self) -> None:
        if self._is_closed:
            return
        try:
            self.sync()
        finally:
            self._is_closed = True
            if self._file is not None:
                self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _quarantine(file: BinaryIO, path: Path, start: int) -> Path:
    """Copy everything from byte `start` to a sidecar file, so recovery never destroys data.

    A failed CRC followed by valid records may be a torn unsynced batch or damage to synced
    records; the two cannot be told apart, so the bytes are kept for an operator to inspect.
    """
    sidecar = path.with_name(f"{path.name}.torn-{start}-{time.time_ns()}")
    file.seek(start)
    with sidecar.open("xb") as out:
        shutil.copyfileobj(file, out)
        out.flush()
        os.fsync(out.fileno())
    fsync_directory(path.parent)
    return sidecar
