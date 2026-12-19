"""The Tape: Meridian's append-only, replayable record of market events and order commands."""

from meridian.tape._format import TapeCorruptError, TapeRecord
from meridian.tape._segments import TapeSegment
from meridian.tape.reader import read_tape, tape_segments
from meridian.tape.writer import TapeWriter

__all__ = [
    "TapeCorruptError",
    "TapeRecord",
    "TapeSegment",
    "TapeWriter",
    "read_tape",
    "tape_segments",
]
