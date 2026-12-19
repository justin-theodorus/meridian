import os
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

from meridian.tape._format import HEADER_SIZE, TapeRecord, decode_record, payload_length


class TapeCorruptError(Exception):
    """A record passed its CRC check but breaks the Tape's structure, so it is not a torn tail."""


def read_tape(path: str | os.PathLike[str]) -> Iterator[TapeRecord]:
    """Yield the Tape records in a file, in order, stopping at a torn tail."""
    with Path(path).open("rb") as file:
        yield from (record for record, _ in scan(file))


def scan(file: BinaryIO) -> Iterator[tuple[TapeRecord, int]]:
    """Yield each record from the start of `file` with the byte position just past it.

    Stops silently at the first incomplete or CRC-failing record: that is a torn tail.
    """
    file.seek(0)
    size = os.fstat(file.fileno()).st_size
    position = 0
    expected_offset: int | None = None
    while size - position >= HEADER_SIZE:
        header = file.read(HEADER_SIZE)
        length = payload_length(header)
        # Checked before reading so a corrupt length never triggers a huge allocation.
        if length > size - position - HEADER_SIZE:
            return
        record = decode_record(header, file.read(length))
        if record is None:
            return
        if expected_offset is not None and record.offset != expected_offset:
            raise TapeCorruptError(
                f"Tape offset {record.offset} at byte {position} follows "
                f"Tape offset {expected_offset - 1}"
            )
        position += HEADER_SIZE + length
        expected_offset = record.offset + 1
        yield record, position
