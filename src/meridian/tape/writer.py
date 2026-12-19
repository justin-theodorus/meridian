import contextlib
import logging
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Self

from meridian.tape._format import TapeRecord, encode
from meridian.tape.reader import scan

DEFAULT_SYNC_EVERY_RECORDS = 1000
DEFAULT_SYNC_EVERY_SECONDS = 0.2

logger = logging.getLogger(__name__)


class TapeWriter:
    """Appends Tape records to one file, fsyncing them in batches.

    Opening an existing file keeps every record up to the first incomplete or corrupt one,
    moves everything after it to a `<name>.torn-*` sidecar, and continues from the next Tape
    offset.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        sync_every_records: int = DEFAULT_SYNC_EVERY_RECORDS,
        sync_every_seconds: float = DEFAULT_SYNC_EVERY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if sync_every_records < 1:
            raise ValueError("sync_every_records must be at least 1")
        if sync_every_seconds <= 0:
            raise ValueError("sync_every_seconds must be positive")
        self._sync_every_records = sync_every_records
        self._sync_every_seconds = sync_every_seconds
        self._clock = clock
        self._oldest_unsynced_at: float | None = None

        file_path = Path(path)
        try:
            file_path.touch(exist_ok=False)
        except FileExistsError:
            pass
        else:
            _fsync_directory(file_path.parent)
        self._file = file_path.open("r+b")
        try:
            self._next_offset = self._recover(file_path)
        except BaseException:
            self._file.close()
            raise
        self._durable_offset = self._next_offset

    def _recover(self, path: Path) -> int:
        """Quarantine and truncate any torn tail, and return the next Tape offset."""
        next_offset = 0
        end = 0
        for record, record_end in scan(self._file):
            next_offset = record.offset + 1
            end = record_end
        torn_bytes = os.fstat(self._file.fileno()).st_size - end
        if torn_bytes:
            sidecar = _quarantine(self._file, path, end)
            logger.warning(
                "Moved %d bytes from byte %d of %s to %s; the Tape continues at Tape offset %d",
                torn_bytes,
                end,
                path,
                sidecar,
                next_offset,
            )
        self._file.truncate(end)
        self._file.seek(end)
        self._file.flush()
        os.fsync(self._file.fileno())
        return next_offset

    @property
    def next_offset(self) -> int:
        """Tape offset the next appended record gets."""
        return self._next_offset

    @property
    def durable_offset(self) -> int:
        """Every record with a Tape offset below this one has been fsynced."""
        return self._durable_offset

    def append(self, timestamp_ns: int, record_type: int, payload: bytes) -> int:
        """Append one record and return its Tape offset."""
        self._ensure_open()
        offset = self._next_offset
        data = encode(TapeRecord(offset, timestamp_ns, record_type, payload))
        try:
            self._file.write(data)
        except BaseException:
            self._abandon()
            raise
        self._next_offset = offset + 1
        if self._oldest_unsynced_at is None:
            self._oldest_unsynced_at = self._clock()
        self.sync_if_due()
        return offset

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
        try:
            self._file.flush()
            os.fsync(self._file.fileno())
        except BaseException:
            self._abandon()
            raise
        self._durable_offset = self._next_offset
        self._oldest_unsynced_at = None

    def _ensure_open(self) -> None:
        if self._file.closed:
            raise ValueError("TapeWriter is closed; reopen the Tape to recover and continue")

    def _abandon(self) -> None:
        """Stop writing after a failed write or fsync, leaving recovery to the next open.

        Appending past a write that may be partly on disk would bury good records behind a
        torn fragment, and a retried fsync can report success for pages the kernel dropped.
        """
        # The failure that brought us here is the one the caller needs to see.
        with contextlib.suppress(OSError):
            self._file.close()

    def close(self) -> None:
        if self._file.closed:
            return
        try:
            self.sync()
        finally:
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


def _fsync_directory(directory: Path) -> None:
    """Make a newly created file's directory entry durable."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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
    _fsync_directory(path.parent)
    return sidecar
