"""Segment files of a Tape directory.

A Tape is a directory of segment files. Each segment's name holds its first Tape offset and
first timestamp, so the directory listing is the index used to seek without opening
earlier segments:

    00000000000000000042_+1700000000000000000.tape      the active segment
    00000000000000000000_+1699999999000000000.tape.gz   a closed segment, gzip-compressed
"""

import gzip
import io
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from meridian.tape._format import TapeCorruptError

_NAME = re.compile(r"(?P<offset>\d{20})_(?P<timestamp>[+-]\d{19})\.tape(?P<gz>\.gz)?")
_COMPRESSED_SUFFIX = ".gz"
_PARTIAL_SUFFIX = ".gz.partial"
# zlib's middle level: most of level 9's ratio at a fraction of its time, since rolls block appends.
_COMPRESS_LEVEL = 6


@dataclass(frozen=True, slots=True)
class TapeSegment:
    """One segment file and the index entry its name holds."""

    first_offset: int
    first_timestamp_ns: int
    path: Path
    is_compressed: bool


def segment_path(directory: Path, first_offset: int, first_timestamp_ns: int) -> Path:
    return directory / f"{first_offset:020d}_{first_timestamp_ns:+020d}.tape"


def list_segments(directory: Path) -> list[TapeSegment]:
    """Return the Tape's segments ordered by first Tape offset.

    When a crash during compression left both copies of a segment, the compressed one wins:
    it is renamed into place only once complete.
    """
    by_offset: dict[int, TapeSegment] = {}
    for path in directory.iterdir():
        match = _NAME.fullmatch(path.name)
        if match is None:
            continue
        segment = TapeSegment(
            first_offset=int(match["offset"]),
            first_timestamp_ns=int(match["timestamp"]),
            path=path,
            is_compressed=match["gz"] is not None,
        )
        other = by_offset.get(segment.first_offset)
        if other is not None and other.first_timestamp_ns != segment.first_timestamp_ns:
            raise TapeCorruptError(f"{other.path.name} and {path.name} start at one Tape offset")
        if other is None or segment.is_compressed:
            by_offset[segment.first_offset] = segment
    return [by_offset[offset] for offset in sorted(by_offset)]


def open_segment(segment: TapeSegment) -> io.BufferedIOBase:
    if segment.is_compressed:
        return gzip.open(segment.path, "rb")
    try:
        return segment.path.open("rb")
    except FileNotFoundError:
        # A writer compressed it after it was listed.
        return gzip.open(_compressed_path(segment.path), "rb")


def compress_segment(path: Path) -> None:
    """Replace a closed segment with its compressed copy, durably, at every step.

    A crash leaves either the original, or both copies (readers prefer the compressed one),
    plus at most a partial file that `remove_compression_leftovers` deletes.
    """
    partial = path.with_name(path.name + _PARTIAL_SUFFIX)
    with path.open("rb") as source, partial.open("wb") as raw:
        # Empty name and zero mtime keep the output identical for identical segments.
        with gzip.GzipFile(
            filename="", mode="wb", compresslevel=_COMPRESS_LEVEL, fileobj=raw, mtime=0
        ) as compressed:
            shutil.copyfileobj(source, compressed)
        raw.flush()
        os.fsync(raw.fileno())
    os.replace(partial, _compressed_path(path))
    fsync_directory(path.parent)
    path.unlink()
    fsync_directory(path.parent)


def remove_compression_leftovers(directory: Path) -> None:
    """Delete partial compressed copies and originals whose compressed copy is complete."""
    has_removed = False
    for path in directory.iterdir():
        is_partial = path.name.endswith(_PARTIAL_SUFFIX)
        is_superseded = _NAME.fullmatch(path.name) is not None and _compressed_path(path).exists()
        if is_partial or is_superseded:
            path.unlink()
            has_removed = True
    if has_removed:
        fsync_directory(directory)


def _compressed_path(path: Path) -> Path:
    return path.with_name(path.name + _COMPRESSED_SUFFIX)


def fsync_directory(directory: Path) -> None:
    """Make a created, renamed or deleted directory entry durable."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
