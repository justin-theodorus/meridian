import bisect
import gzip
import io
import os
import zlib
from collections.abc import Iterator
from pathlib import Path

from meridian.tape._format import (
    HEADER_SIZE,
    TapeCorruptError,
    TapeRecord,
    decode_record,
    payload_length,
)
from meridian.tape._segments import TapeSegment, list_segments, open_segment

# Payloads are read in chunks so a corrupt length never triggers a huge allocation.
_READ_CHUNK_BYTES = 1 << 20
_DECOMPRESSION_ERRORS = (gzip.BadGzipFile, EOFError, zlib.error)


def tape_segments(directory: str | os.PathLike[str]) -> list[TapeSegment]:
    """Return the Tape's index: every segment with its first Tape offset and timestamp, in order."""
    return list_segments(Path(directory))


def read_tape(
    directory: str | os.PathLike[str],
    *,
    from_offset: int | None = None,
    from_timestamp_ns: int | None = None,
) -> Iterator[TapeRecord]:
    """Yield the Tape's records in order, stopping at a torn tail in the active segment.

    `from_offset` starts at that Tape offset and `from_timestamp_ns` at the first record stamped
    at or after it. Either one opens only the segment holding that record and the ones after it.
    """
    if from_offset is not None and from_timestamp_ns is not None:
        raise ValueError("Seek by from_offset or from_timestamp_ns, not both")
    segments = list_segments(Path(directory))
    if from_offset is not None:
        start = bisect.bisect_right(segments, from_offset, key=lambda s: s.first_offset) - 1
    elif from_timestamp_ns is not None:
        # Records stamped at the target may end the segment before the first one named with it.
        start = (
            bisect.bisect_left(segments, from_timestamp_ns, key=lambda s: s.first_timestamp_ns) - 1
        )
    else:
        start = 0
    return _read(segments[max(start, 0) :], from_offset, from_timestamp_ns)


def _read(
    segments: list[TapeSegment], from_offset: int | None, from_timestamp_ns: int | None
) -> Iterator[TapeRecord]:
    previous: TapeRecord | None = None
    for index, segment in enumerate(segments):
        if previous is not None:
            _check_follows(previous, segment)
        is_active = index == len(segments) - 1 and not segment.is_compressed
        for record in segment_records(segment, strict=not is_active):
            previous = record
            if from_offset is not None and record.offset < from_offset:
                continue
            if from_timestamp_ns is not None and record.timestamp_ns < from_timestamp_ns:
                continue
            yield record


def segment_records(segment: TapeSegment, *, strict: bool) -> Iterator[TapeRecord]:
    """Yield a segment's records; with `strict`, a torn tail raises instead of ending quietly."""
    with open_segment(segment) as stream:
        try:
            yield from (record for record, _ in scan(stream, segment, strict=strict))
        except _DECOMPRESSION_ERRORS as error:
            raise TapeCorruptError(f"{segment.path} cannot be decompressed: {error}") from error


def scan(
    stream: io.BufferedIOBase, segment: TapeSegment, *, strict: bool
) -> Iterator[tuple[TapeRecord, int]]:
    """Yield each record from the start of a segment with the byte position just past it.

    The first incomplete or CRC-failing record ends the scan silently, as a torn tail; with
    `strict` it raises instead, for segments that were closed whole.
    """
    position = 0
    previous: TapeRecord | None = None
    while header := stream.read(HEADER_SIZE):
        record = None
        if len(header) == HEADER_SIZE:
            length = payload_length(header)
            payload = _read_up_to(stream, length)
            if len(payload) == length:
                record = decode_record(header, payload)
        if record is None:
            if strict:
                raise TapeCorruptError(f"{segment.path} has a torn or corrupt record at {position}")
            return
        _check_order(segment, previous, record, position)
        position += HEADER_SIZE + len(record.payload)
        previous = record
        yield record, position
    if strict and previous is None:
        raise TapeCorruptError(f"{segment.path} holds no records")


def _check_order(
    segment: TapeSegment, previous: TapeRecord | None, record: TapeRecord, position: int
) -> None:
    if previous is None:
        if (record.offset, record.timestamp_ns) != (
            segment.first_offset,
            segment.first_timestamp_ns,
        ):
            raise TapeCorruptError(
                f"{segment.path} starts with Tape offset {record.offset} "
                f"at timestamp_ns {record.timestamp_ns}, not what its name says"
            )
        return
    if record.offset != previous.offset + 1:
        raise TapeCorruptError(
            f"Tape offset {record.offset} at byte {position} of {segment.path} "
            f"follows Tape offset {previous.offset}"
        )
    if record.timestamp_ns < previous.timestamp_ns:
        raise TapeCorruptError(
            f"Tape offset {record.offset} in {segment.path} is stamped before Tape offset "
            f"{previous.offset}"
        )


def _check_follows(previous: TapeRecord, segment: TapeSegment) -> None:
    if segment.first_offset != previous.offset + 1:
        raise TapeCorruptError(
            f"{segment.path} starts at Tape offset {segment.first_offset}, "
            f"but the previous segment ends at Tape offset {previous.offset}"
        )
    if segment.first_timestamp_ns < previous.timestamp_ns:
        raise TapeCorruptError(
            f"{segment.path} starts before the previous segment's last record was stamped"
        )


def _read_up_to(stream: io.BufferedIOBase, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(min(remaining, _READ_CHUNK_BYTES))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)
