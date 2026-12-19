import errno
import gzip
import itertools
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from meridian.tape import TapeCorruptError, TapeRecord, TapeWriter, read_tape, tape_segments

MARKET_EVENT = 1
# On-disk header: length, CRC32, Tape offset, timestamp and type.
HEADER_BYTES = 26
# Two 100-byte records fit in a 250-byte segment; a third rolls it.
RECORD_BYTES = 100
SEGMENT_BYTES = 250


def _record(
    offset: int, timestamp_ns: int, payload_bytes: int = RECORD_BYTES - HEADER_BYTES
) -> TapeRecord:
    return TapeRecord(offset, timestamp_ns, MARKET_EVENT, bytes([offset % 256]) * payload_bytes)


def _write(tape: Path, records: list[TapeRecord], segment_bytes: int = SEGMENT_BYTES) -> None:
    with TapeWriter(tape, segment_bytes=segment_bytes) as writer:
        for record in records:
            assert writer.append(record.timestamp_ns, record.record_type, record.payload) == (
                record.offset
            )


def test_segments_roll_before_a_record_would_exceed_the_segment_size(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    records = [_record(offset, 1000 + offset) for offset in range(7)]

    _write(tape, records)

    segments = tape_segments(tape)
    assert [segment.first_offset for segment in segments] == [0, 2, 4, 6]
    assert [segment.first_timestamp_ns for segment in segments] == [1000, 1002, 1004, 1006]
    assert list(read_tape(tape)) == records


def test_a_record_larger_than_the_segment_size_gets_a_segment_of_its_own(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    records = [_record(0, 1, 10), _record(1, 2, 3 * SEGMENT_BYTES), _record(2, 3, 10)]

    _write(tape, records)

    assert [segment.first_offset for segment in tape_segments(tape)] == [0, 1, 2]
    assert list(read_tape(tape)) == records


def test_reading_is_seamless_across_segments_written_in_several_sessions(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    records = [_record(offset, 1000 + offset) for offset in range(9)]

    for session in itertools.batched(records, 3, strict=True):
        _write(tape, list(session))

    assert [segment.first_offset for segment in tape_segments(tape)] == [0, 2, 4, 6, 8]
    assert list(read_tape(tape)) == records


# Equal timestamps straddle segment boundaries, so a seek must not start at the segment
# whose first timestamp matches.
TIMESTAMPS = [10, 10, 20, 20, 20, 30, 40, 40, 40, 40, 50]


@pytest.fixture
def seekable_tape(tmp_path: Path) -> tuple[Path, list[TapeRecord]]:
    tape = tmp_path / "btcusdt"
    records = [_record(offset, timestamp) for offset, timestamp in enumerate(TIMESTAMPS)]
    _write(tape, records)
    assert len(tape_segments(tape)) == 6
    return tape, records


def test_seeking_by_tape_offset_lands_on_that_record(
    seekable_tape: tuple[Path, list[TapeRecord]],
) -> None:
    tape, records = seekable_tape

    for offset in range(len(records) + 2):
        assert list(read_tape(tape, from_offset=offset)) == records[offset:], offset


def test_seeking_by_timestamp_lands_on_the_first_record_at_or_after_it(
    seekable_tape: tuple[Path, list[TapeRecord]],
) -> None:
    tape, records = seekable_tape

    for timestamp in range(0, 60):
        expected = [record for record in records if record.timestamp_ns >= timestamp]
        assert list(read_tape(tape, from_timestamp_ns=timestamp)) == expected, timestamp


def test_seeking_never_reads_the_segments_before_the_target(
    seekable_tape: tuple[Path, list[TapeRecord]],
) -> None:
    tape, records = seekable_tape
    first, second, *_ = tape_segments(tape)
    for segment in (first, second):
        segment.path.write_bytes(b"not a segment")

    with pytest.raises(TapeCorruptError):
        list(read_tape(tape))
    assert list(read_tape(tape, from_offset=4)) == records[4:]
    assert list(read_tape(tape, from_timestamp_ns=30)) == records[5:]


def test_seeking_by_offset_and_timestamp_at_once_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="from_offset or from_timestamp_ns"):
        read_tape(tmp_path, from_offset=1, from_timestamp_ns=1)


def test_closed_segments_are_compressed_and_still_readable(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    records = [TapeRecord(offset, offset, MARKET_EVENT, bytes(900)) for offset in range(4)]

    _write(tape, records, segment_bytes=1000)

    *closed, active = tape_segments(tape)
    assert [segment.is_compressed for segment in closed] == [True, True, True]
    assert not active.is_compressed
    assert all(segment.path.stat().st_size < 100 for segment in closed)
    assert list(read_tape(tape)) == records


def _truncate_half(data: bytes) -> bytes:
    return data[: len(data) // 2]


def _flip_middle_byte(data: bytes) -> bytes:
    middle = len(data) // 2
    return data[:middle] + bytes([data[middle] ^ 0xFF]) + data[middle + 1 :]


@pytest.mark.parametrize("damage", [_truncate_half, _flip_middle_byte])
def test_a_damaged_closed_segment_is_reported_not_skipped(
    tmp_path: Path, damage: Callable[[bytes], bytes]
) -> None:
    tape = tmp_path / "btcusdt"
    _write(tape, [_record(offset, offset) for offset in range(5)])
    closed = tape_segments(tape)[1]
    closed.path.write_bytes(damage(closed.path.read_bytes()))

    with pytest.raises(TapeCorruptError):
        list(read_tape(tape))
    with pytest.raises(TapeCorruptError):
        list(read_tape(tape, from_offset=2))


def test_a_crash_at_any_step_of_a_roll_keeps_every_acknowledged_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [_record(offset, offset) for offset in range(5)]
    real_fsync = os.fsync

    for failing_call in itertools.count():
        tape = tmp_path / str(failing_call)
        writer = TapeWriter(tape, segment_bytes=SEGMENT_BYTES)
        for record in records[:2]:
            writer.append(record.timestamp_ns, record.record_type, record.payload)
        calls = itertools.count()

        def crash_on_one_fsync(fd: int) -> None:
            if next(calls) == failing_call:  # noqa: B023
                raise OSError(errno.EIO, "I/O error")
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", crash_on_one_fsync)
        try:
            writer.append(records[2].timestamp_ns, records[2].record_type, records[2].payload)
        except OSError:
            has_crashed = True
        else:
            has_crashed = False
        finally:
            monkeypatch.undo()
        writer.close()

        recovered = list(read_tape(tape))
        assert recovered in (records[:2], records[:3]), failing_call
        if not has_crashed:
            assert recovered == records[:3]
            break

        with TapeWriter(tape, segment_bytes=SEGMENT_BYTES) as reopened:
            assert reopened.next_offset == len(recovered)
            for record in records[len(recovered) :]:
                reopened.append(record.timestamp_ns, record.record_type, record.payload)

        assert list(read_tape(tape)) == records, failing_call
        segments = tape_segments(tape)
        assert [segment.is_compressed for segment in segments] == [True, True, False]
        assert sorted(tape.iterdir()) == sorted(segment.path for segment in segments)

    assert failing_call > 0


def test_a_compressed_segment_that_decompresses_but_ends_torn_is_reported(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    _write(tape, [_record(offset, offset) for offset in range(5)])
    *_, closed, active = tape_segments(tape)
    # A crash between a roll and the next append leaves a compressed segment last.
    active.path.unlink()
    whole = gzip.decompress(closed.path.read_bytes())
    closed.path.write_bytes(gzip.compress(whole[:-1]))

    with pytest.raises(TapeCorruptError, match="torn"):
        list(read_tape(tape))
