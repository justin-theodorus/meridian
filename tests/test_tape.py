import errno
import logging
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from meridian.tape import TapeCorruptError, TapeRecord, TapeWriter, read_tape, tape_segments

MARKET_EVENT = 1
ORDER_COMMAND = 2


def test_records_read_back_identically_in_order_with_consecutive_offsets(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    with TapeWriter(tape) as writer:
        first = writer.append(1_700_000_000_000_000_000, MARKET_EVENT, b"depth")
        second = writer.append(1_700_000_000_000_000_500, ORDER_COMMAND, b"")
        third = writer.append(1_700_000_000_000_001_000, MARKET_EVENT, b"\x00\xff" * 300)

    assert (first, second, third) == (0, 1, 2)
    assert list(read_tape(tape)) == [
        TapeRecord(0, 1_700_000_000_000_000_000, MARKET_EVENT, b"depth"),
        TapeRecord(1, 1_700_000_000_000_000_500, ORDER_COMMAND, b""),
        TapeRecord(2, 1_700_000_000_000_001_000, MARKET_EVENT, b"\x00\xff" * 300),
    ]


def test_appending_after_reopen_continues_from_next_tape_offset(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    with TapeWriter(tape) as writer:
        writer.append(10, MARKET_EVENT, b"a")
        writer.append(20, MARKET_EVENT, b"b")

    with TapeWriter(tape) as writer:
        assert writer.next_offset == 2
        assert writer.append(30, ORDER_COMMAND, b"c") == 2

    assert [record.offset for record in read_tape(tape)] == [0, 1, 2]


@pytest.fixture
def fsync_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record every fsync of a data file, not a directory, while still performing it."""
    calls: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return calls


RECORDS = [
    TapeRecord(0, 100, MARKET_EVENT, b""),
    TapeRecord(1, 200, ORDER_COMMAND, b"x"),
    TapeRecord(2, 300, MARKET_EVENT, b"depth" * 10),
    TapeRecord(3, 400, MARKET_EVENT, bytes(range(256))),
    TapeRecord(4, 500, ORDER_COMMAND, b"zzz"),
]


# Each filler record is exactly one segment, so the damaged records sit in the active segment
# behind two closed, compressed ones.
SEGMENT_BYTES = 1000
HEADER_BYTES = 26
CLOSED = [
    TapeRecord(offset, 10 + offset, MARKET_EVENT, b"f" * (SEGMENT_BYTES - HEADER_BYTES))
    for offset in range(2)
]
ACTIVE = [replace(record, offset=record.offset + len(CLOSED)) for record in RECORDS]


def _write_one_by_one(tape: Path, records: list[TapeRecord]) -> list[int]:
    """Write each record in its own session and return the active segment's size after each."""
    ends = []
    for record in records:
        with TapeWriter(tape, segment_bytes=SEGMENT_BYTES) as writer:
            writer.append(record.timestamp_ns, record.record_type, record.payload)
        ends.append(_active_segment(tape).stat().st_size)
    return ends


def _active_segment(tape: Path) -> Path:
    return tape_segments(tape)[-1].path


def _quarantined(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.torn-*"))


def _truncate(data: bytes, position: int) -> bytes:
    return data[:position]


def _flip_byte(data: bytes, position: int) -> bytes:
    return data[:position] + bytes([data[position] ^ 0xFF]) + data[position + 1 :]


def _scramble_tail(data: bytes, position: int) -> bytes:
    return data[:position] + bytes(byte ^ 0xFF for byte in data[position:])


@pytest.mark.parametrize("damage", [_truncate, _flip_byte, _scramble_tail])
def test_reopen_recovers_every_fully_written_record_and_nothing_else(
    tmp_path: Path, damage: Callable[[bytes, int], bytes]
) -> None:
    pristine = tmp_path / "pristine"
    _write_one_by_one(pristine, CLOSED)
    ends = _write_one_by_one(pristine, ACTIVE)
    active_name = _active_segment(pristine).name
    data = (pristine / active_name).read_bytes()

    for position in range(len(data)):
        tape = tmp_path / str(position)
        shutil.copytree(pristine, tape)
        segment = tape / active_name
        damaged = damage(data, position)
        segment.write_bytes(damaged)
        intact = [r for r, end in zip(ACTIVE, ends, strict=True) if end <= position]
        torn = damaged[ends[len(intact) - 1] if intact else 0 :]
        expected = CLOSED + intact

        with TapeWriter(tape, segment_bytes=SEGMENT_BYTES) as writer:
            assert writer.next_offset == len(expected), f"position {position}"
            if len(intact) < len(ACTIVE):
                lost = ACTIVE[len(intact)]
                writer.append(lost.timestamp_ns, lost.record_type, lost.payload)
                expected.append(lost)

        assert list(read_tape(tape)) == expected, f"position {position}"
        with TapeWriter(tape, segment_bytes=SEGMENT_BYTES):
            pass
        assert list(read_tape(tape)) == expected, f"position {position} after second reopen"
        quarantined = [sidecar.read_bytes() for sidecar in _quarantined(segment)]
        assert quarantined == ([torn] if torn else []), f"position {position}"


def test_fsync_is_batched_by_record_count(tmp_path: Path, fsync_calls: list[int]) -> None:
    tape = tmp_path / "btcusdt"
    with TapeWriter(tape, sync_every_records=3, sync_every_seconds=3600) as writer:
        opened = len(fsync_calls)
        writer.append(1, MARKET_EVENT, b"a")
        writer.append(2, MARKET_EVENT, b"b")
        assert writer.durable_offset == 0
        assert len(fsync_calls) == opened

        writer.append(3, MARKET_EVENT, b"c")
        assert writer.durable_offset == 3
        assert len(fsync_calls) == opened + 1
        assert [record.offset for record in read_tape(tape)] == [0, 1, 2]

        writer.append(4, MARKET_EVENT, b"d")
        assert writer.durable_offset == 3
        assert len(fsync_calls) == opened + 1


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_fsync_is_batched_by_time_window(tmp_path: Path, fsync_calls: list[int]) -> None:
    tape = tmp_path / "btcusdt"
    clock = FakeClock()
    with TapeWriter(tape, sync_every_records=1000, sync_every_seconds=0.25, clock=clock) as writer:
        opened = len(fsync_calls)
        writer.append(1, MARKET_EVENT, b"a")
        clock.now = 0.125
        writer.append(2, MARKET_EVENT, b"b")
        assert writer.durable_offset == 0
        assert len(fsync_calls) == opened

        clock.now = 0.25
        writer.append(3, MARKET_EVENT, b"c")
        assert writer.durable_offset == 3
        assert len(fsync_calls) == opened + 1
        assert [record.offset for record in read_tape(tape)] == [0, 1, 2]


def test_time_window_fsync_is_due_without_further_appends(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    clock = FakeClock()
    with TapeWriter(tape, sync_every_records=1000, sync_every_seconds=0.25, clock=clock) as writer:
        clock.now = 4.0
        writer.append(1, MARKET_EVENT, b"a")
        clock.now = 4.125
        writer.sync_if_due()
        assert writer.durable_offset == 0

        clock.now = 4.25
        writer.sync_if_due()
        assert writer.durable_offset == 1


def test_reopen_and_read_refuse_a_tape_whose_offsets_are_not_consecutive(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    with TapeWriter(tape) as writer:
        writer.append(1, MARKET_EVENT, b"a")
        writer.append(2, MARKET_EVENT, b"b")
    segment = _active_segment(tape)
    segment.write_bytes(segment.read_bytes() * 2)

    with pytest.raises(TapeCorruptError, match="Tape offset 0"):
        list(read_tape(tape))
    with pytest.raises(TapeCorruptError, match="Tape offset 0"):
        TapeWriter(tape)


@pytest.mark.parametrize(
    ("timestamp_ns", "record_type", "message"),
    [
        (2**63, MARKET_EVENT, "timestamp_ns"),
        (-(2**63) - 1, MARKET_EVENT, "timestamp_ns"),
        (1, -1, "record_type"),
        (1, 2**16, "record_type"),
    ],
)
def test_append_rejects_fields_that_do_not_fit_the_record_format(
    tmp_path: Path, timestamp_ns: int, record_type: int, message: str
) -> None:
    tape = tmp_path / "btcusdt"
    with TapeWriter(tape) as writer:
        with pytest.raises(ValueError, match=message):
            writer.append(timestamp_ns, record_type, b"x")
        assert writer.append(1, MARKET_EVENT, b"ok") == 0

    assert list(read_tape(tape)) == [TapeRecord(0, 1, MARKET_EVENT, b"ok")]


def test_append_rejects_a_timestamp_earlier_than_the_previous_record(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    with TapeWriter(tape) as writer:
        writer.append(20, MARKET_EVENT, b"a")
        with pytest.raises(ValueError, match="timestamp_ns 19"):
            writer.append(19, MARKET_EVENT, b"b")
        assert writer.append(20, MARKET_EVENT, b"c") == 1

    with TapeWriter(tape) as writer, pytest.raises(ValueError, match="timestamp_ns 19"):
        writer.append(19, MARKET_EVENT, b"d")

    assert [record.payload for record in read_tape(tape)] == [b"a", b"c"]


def test_writer_rejects_non_positive_segment_and_sync_settings(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    with pytest.raises(ValueError, match="segment_bytes"):
        TapeWriter(tape, segment_bytes=0)
    with pytest.raises(ValueError, match="sync_every_records"):
        TapeWriter(tape, sync_every_records=0)
    with pytest.raises(ValueError, match="sync_every_seconds"):
        TapeWriter(tape, sync_every_seconds=0.0)


def _inode(tape: Path) -> int:
    fd = os.open(tape, os.O_RDONLY)
    try:
        return os.fstat(fd).st_ino
    finally:
        os.close(fd)


def test_creating_a_tape_and_its_first_segment_fsyncs_both_directories(tmp_path: Path) -> None:
    tape = tmp_path / "btcusdt"
    synced_inodes: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        synced_inodes.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", spy)
        with TapeWriter(tape) as writer:
            writer.append(1, MARKET_EVENT, b"a")

    assert _inode(tmp_path) in synced_inodes
    assert _inode(tape) in synced_inodes


def test_writer_refuses_appends_after_a_failed_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tape = tmp_path / "btcusdt"
    writer = TapeWriter(tape, sync_every_records=2)
    writer.append(1, MARKET_EVENT, b"a")

    def failing_fsync(fd: int) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="I/O error"):
        writer.append(2, MARKET_EVENT, b"b")
    monkeypatch.undo()

    assert writer.durable_offset == 0
    with pytest.raises(ValueError, match="closed"):
        writer.append(3, MARKET_EVENT, b"c")
    writer.close()

    with TapeWriter(tape) as reopened:
        assert reopened.next_offset == len(list(read_tape(tape)))


def test_reopen_warns_where_it_quarantined_the_torn_tail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tape = tmp_path / "btcusdt"
    _write_one_by_one(tape, RECORDS)
    segment = _active_segment(tape)
    data = segment.read_bytes()
    segment.write_bytes(_flip_byte(data, 0))

    with caplog.at_level(logging.WARNING), TapeWriter(tape) as writer:
        assert writer.next_offset == 0

    [sidecar] = _quarantined(segment)
    assert sidecar.read_bytes() == _flip_byte(data, 0)
    assert str(sidecar) in caplog.text
    assert f"{len(data)} bytes" in caplog.text


def test_last_timestamp_survives_reopening_the_tape(tmp_path: Path) -> None:
    with TapeWriter(tmp_path) as writer:
        before = writer.last_timestamp_ns
        writer.append(1_700_000_000_000_000_000, 1, b"")

    with TapeWriter(tmp_path) as writer:
        reopened = writer.last_timestamp_ns

    assert (before, reopened) == (None, 1_700_000_000_000_000_000)
