"""The Tape: Meridian's append-only, replayable record of market events and order commands."""

from meridian.tape._format import TapeRecord
from meridian.tape.reader import TapeCorruptError, read_tape
from meridian.tape.writer import TapeWriter

__all__ = ["TapeCorruptError", "TapeRecord", "TapeWriter", "read_tape"]
