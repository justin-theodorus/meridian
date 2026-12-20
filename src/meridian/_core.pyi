"""Meridian native module."""

import os

import meridian.tape._format


def add(a: int, b: int) -> int:
    """Add two integers."""

class TapeCorruptError(meridian.tape._format.TapeCorruptError):
    pass

class TapeReader:
    """
    Stream a Tape directory's records through the C++ reader the engine uses, as (offset, timestamp_ns, record_type, payload) tuples.

    Returns the records meridian.tape.read_tape returns, seeks the same way and stops at a torn tail in the same place.
    """

    def __init__(self, directory: str | os.PathLike[str], *, from_offset: int | None = None, from_timestamp_ns: int | None = None) -> None: ...

    def __iter__(self) -> TapeReader: ...

    def __next__(self) -> tuple[int, int, int, bytes]: ...
