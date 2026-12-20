"""Parity between the Python Tape writer and the C++ Tape reader the engine streams from."""

import gzip
import random
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from meridian import _core
from meridian.tape import TapeCorruptError, TapeRecord, TapeWriter, read_tape, tape_segments

MARKET_EVENT = 1
ORDER_COMMAND = 2
SEGMENT_BYTES = 400
RECORDS_PER_SESSION = 25


def _read_cpp(tape: Path, **seek: int) -> list[TapeRecord]:
    return [TapeRecord(*record) for record in _core.TapeReader(tape, **seek)]


def _records(count: int, seed: int = 5) -> list[TapeRecord]:
    rng = random.Random(seed)
    records = []
    timestamp_ns = 1_700_000_000_000_000_000
    for offset in range(count):
        timestamp_ns += rng.choice([0, 0, 1, 250, 10**9])
        payload = rng.randbytes(rng.choice([0, 1, 26, 90, 300, 2 * SEGMENT_BYTES]))
        records.append(
            TapeRecord(offset, timestamp_ns, rng.choice([MARKET_EVENT, ORDER_COMMAND]), payload)
        )
    return records


def _write(tape: Path, records: list[TapeRecord]) -> None:
    with TapeWriter(tape, segment_bytes=SEGMENT_BYTES) as writer:
        for record in records:
            writer.append(record.timestamp_ns, record.record_type, record.payload)


@pytest.fixture
def records() -> list[TapeRecord]:
    return _records(60)


@pytest.fixture
def tape(tmp_path: Path, records: list[TapeRecord]) -> Path:
    tape = tmp_path / "btcusdt"
    # Several sessions, so the Tape holds segments closed by rolls and by reopening alike.
    for start in range(0, len(records), RECORDS_PER_SESSION):
        _write(tape, records[start : start + RECORDS_PER_SESSION])
    segments = tape_segments(tape)
    assert len(segments) > 10
    assert all(segment.is_compressed for segment in segments[:-1])
    return tape


def test_cpp_reader_returns_every_record_the_python_writer_wrote(
    tape: Path, records: list[TapeRecord]
) -> None:
    assert _read_cpp(tape) == records


def test_cpp_reader_seeks_by_tape_offset_like_the_python_reader(
    tape: Path, records: list[TapeRecord]
) -> None:
    for offset in range(len(records) + 2):
        assert _read_cpp(tape, from_offset=offset) == records[offset:], offset


def test_cpp_reader_seeks_by_timestamp_like_the_python_reader(
    tape: Path, records: list[TapeRecord]
) -> None:
    timestamps = sorted({record.timestamp_ns for record in records})
    targets = {timestamps[0] - 1, timestamps[-1] + 1}
    targets.update(timestamp + delta for timestamp in timestamps for delta in (-1, 0, 1))

    for target in sorted(targets):
        expected = [record for record in records if record.timestamp_ns >= target]
        assert _read_cpp(tape, from_timestamp_ns=target) == expected, target


def _truncate(data: bytes, position: int) -> bytes:
    return data[:position]


def _flip_byte(data: bytes, position: int) -> bytes:
    return data[:position] + bytes([data[position] ^ 0xFF]) + data[position + 1 :]


@pytest.mark.parametrize("damage", [_truncate, _flip_byte])
def test_cpp_reader_stops_at_a_torn_tail_where_the_python_reader_does(
    tmp_path: Path, tape: Path, records: list[TapeRecord], damage: Callable[[bytes, int], bytes]
) -> None:
    active = tape_segments(tape)[-1]
    data = active.path.read_bytes()

    for position in range(len(data)):
        damaged = tmp_path / str(position)
        shutil.copytree(tape, damaged)
        (damaged / active.path.name).write_bytes(damage(data, position))

        expected = list(read_tape(damaged))
        assert expected != records, position
        assert _read_cpp(damaged) == expected, position


def _split_into_two_members(data: bytes) -> bytes:
    whole = gzip.decompress(data)
    middle = len(whole) // 2
    return gzip.compress(whole[:middle]) + gzip.compress(whole[middle:])


def _flip_trailer_crc(data: bytes) -> bytes:
    # The gzip trailer is the CRC32 of the uncompressed data followed by its length.
    return _flip_byte(data, len(data) - 8)


GZIP_CONTAINER_CHANGES: list[Callable[[bytes], bytes]] = [
    lambda data: data[: len(data) // 2],
    lambda data: data + b"junk",
    lambda data: data + bytes(8),
    lambda data: data + gzip.compress(b""),
    _split_into_two_members,
    _flip_trailer_crc,
    lambda data: gzip.decompress(data),
]


@pytest.mark.parametrize("change", GZIP_CONTAINER_CHANGES)
def test_cpp_reader_accepts_and_rejects_the_gzip_containers_the_python_reader_does(
    tape: Path, change: Callable[[bytes], bytes]
) -> None:
    closed = tape_segments(tape)[3]
    closed.path.write_bytes(change(closed.path.read_bytes()))

    try:
        expected = list(read_tape(tape))
    except TapeCorruptError:
        with pytest.raises(TapeCorruptError, match="cannot be decompressed"):
            _read_cpp(tape)
    else:
        assert _read_cpp(tape) == expected


def test_cpp_reader_raises_file_not_found_for_a_missing_tape(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _core.TapeReader(tmp_path / "missing")


def test_cpp_reader_rejects_seeking_by_offset_and_timestamp_at_once(tape: Path) -> None:
    with pytest.raises(ValueError, match="from_offset or from_timestamp_ns"):
        _core.TapeReader(tape, from_offset=1, from_timestamp_ns=1)
