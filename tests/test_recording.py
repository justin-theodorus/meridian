"""Raw messages in, Tape records out, including across restarts and crashes."""

import logging
from pathlib import Path

import pytest
from fake_binance import SYMBOLS, depth_update, snapshot, trade
from recorded_tape import records

from meridian.marketdata import (
    BookSnapshot,
    BookUpdate,
    Gap,
    RawMessage,
    RawSnapshot,
    Trade,
)
from meridian.recorder import Recording
from meridian.tape import TapeWriter, read_tape, tape_segments

NOW = 1_700_000_000_000_000_000


def gaps(tape: Path) -> list[tuple[str, int, int]]:
    return [
        (r.symbol, r.first_venue_sequence, r.last_venue_sequence)
        for r in records(tape)
        if isinstance(r, Gap)
    ]


def bring_in_sync(recording: Recording, symbol: str, sequence: int) -> None:
    """Bring a symbol's book in sync, with `sequence` as the last update received."""
    recording.on_message(depth_update(symbol, sequence, sequence).encode(), NOW)
    assert recording.on_snapshot(symbol, snapshot(sequence).encode(), NOW)


def test_raw_and_normalized_records_are_both_written(tmp_path: Path) -> None:
    messages = [depth_update("BTCUSDT", 101, 103).encode(), trade("BTCUSDT", 7).encode()]

    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(messages[0], NOW)
        recording.on_snapshot("BTCUSDT", snapshot(102).encode(), NOW + 1)
        recording.on_message(messages[1], NOW + 2)

    raw = [r for r in records(tmp_path / "tape") if isinstance(r, RawMessage | RawSnapshot)]
    normalized = [
        r for r in records(tmp_path / "tape") if not isinstance(r, RawMessage | RawSnapshot)
    ]
    assert raw == [
        RawMessage(NOW, messages[0]),
        RawSnapshot("BTCUSDT", NOW + 1, snapshot(102).encode()),
        RawMessage(NOW + 2, messages[1]),
    ]
    assert [type(event) for event in normalized] == [BookSnapshot, BookUpdate, Trade]


def test_gap_is_recorded_and_its_symbol_alone_needs_a_resync(tmp_path: Path) -> None:
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        bring_in_sync(recording, "BTCUSDT", 100)
        bring_in_sync(recording, "ETHUSDT", 500)
        recording.on_message(depth_update("BTCUSDT", 111, 114).encode(), NOW)
        after_gap = recording.symbols_to_resync()
        too_old = recording.on_snapshot("BTCUSDT", snapshot(105).encode(), NOW)
        fresh = recording.on_snapshot("BTCUSDT", snapshot(112).encode(), NOW)
        after_resync = recording.symbols_to_resync()

    assert gaps(tmp_path / "tape") == [("BTCUSDT", 101, 110)]
    assert (after_gap, too_old, fresh, after_resync) == (("BTCUSDT",), False, True, ())


def test_updates_missed_while_the_recorder_was_down_become_a_gap(tmp_path: Path) -> None:
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        bring_in_sync(recording, "BTCUSDT", 100)
        bring_in_sync(recording, "ETHUSDT", 500)

    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(depth_update("BTCUSDT", 131, 140).encode(), NOW)
        recording.on_message(depth_update("ETHUSDT", 501, 510).encode(), NOW)

    assert gaps(tmp_path / "tape") == [("BTCUSDT", 101, 130)]


def test_restart_counts_updates_received_but_still_awaiting_a_snapshot(tmp_path: Path) -> None:
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        bring_in_sync(recording, "BTCUSDT", 100)
        recording.on_message(depth_update("BTCUSDT", 111, 114).encode(), NOW)

    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(depth_update("BTCUSDT", 120, 121).encode(), NOW)

    assert gaps(tmp_path / "tape") == [("BTCUSDT", 101, 110), ("BTCUSDT", 115, 119)]


def test_restart_finds_a_symbol_last_seen_in_an_older_segment(tmp_path: Path) -> None:
    with TapeWriter(tmp_path / "tape", segment_bytes=1000) as writer:
        recording = Recording(writer, SYMBOLS)
        bring_in_sync(recording, "ETHUSDT", 500)
        for sequence in range(100, 120):
            recording.on_message(depth_update("BTCUSDT", sequence, sequence).encode(), NOW)
    assert len(tape_segments(tmp_path / "tape")) > 2

    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(depth_update("ETHUSDT", 505, 505).encode(), NOW)
        recording.on_message(depth_update("BTCUSDT", 121, 121).encode(), NOW)

    assert gaps(tmp_path / "tape") == [("ETHUSDT", 501, 504), ("BTCUSDT", 120, 120)]


def test_a_crash_at_any_byte_leaves_every_missing_update_in_a_gap(tmp_path: Path) -> None:
    whole = tmp_path / "whole"
    with Recording.open(whole, SYMBOLS) as recording:
        bring_in_sync(recording, "BTCUSDT", 100)
        recording.on_message(depth_update("BTCUSDT", 111, 114).encode(), NOW)
        recording.on_snapshot("BTCUSDT", snapshot(112).encode(), NOW)
    (segment,) = tape_segments(whole)
    content = segment.path.read_bytes()

    for cut in range(0, len(content) + 1, 7):
        tape = tmp_path / str(cut)
        tape.mkdir()
        (tape / segment.path.name).write_bytes(content[:cut])
        with Recording.open(tape, SYMBOLS) as recording:
            recording.on_message(depth_update("BTCUSDT", 121, 121).encode(), NOW)

        received = {
            sequence
            for r in records(tape)
            if isinstance(r, BookUpdate)
            for sequence in range(r.first_venue_sequence, r.last_venue_sequence + 1)
        }
        raw_updates = sum(isinstance(r, RawMessage) for r in records(tape))
        missing = {s for _, first, last in gaps(tape) for s in range(first, last + 1)}
        has_seen_100 = raw_updates > 1 or 100 in received
        # 101 to 110 never arrived in any run, so a Tape that knows of 100 must say so.
        assert not has_seen_100 or missing >= set(range(101, 111)), cut
        assert not has_seen_100 or missing >= set(range(115, 121)), cut


def test_message_that_cannot_be_normalized_is_kept_as_raw(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    raw = b'{"stream": "!serverShutdown", "data": {"e": "serverShutdown"}}'

    with caplog.at_level(logging.WARNING), Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(raw, NOW)
        resynced = recording.on_snapshot("BTCUSDT", b"<html>", NOW)

    assert records(tmp_path / "tape") == [
        RawMessage(NOW, raw),
        RawSnapshot("BTCUSDT", NOW, b"<html>"),
    ]
    assert not resynced
    assert "serverShutdown" in caplog.text


def test_update_that_cannot_be_normalized_becomes_a_gap_even_across_a_restart(
    tmp_path: Path,
) -> None:
    malformed = depth_update("BTCUSDT", 101, 101).replace("100.00", "0.000000001").encode()

    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        bring_in_sync(recording, "BTCUSDT", 100)
        recording.on_message(malformed, NOW)
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(depth_update("BTCUSDT", 102, 102).encode(), NOW)

    assert RawMessage(NOW, malformed) in records(tmp_path / "tape")
    assert gaps(tmp_path / "tape") == [("BTCUSDT", 101, 101)]


def test_restart_does_not_count_a_snapshot_as_updates_received(tmp_path: Path) -> None:
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(depth_update("BTCUSDT", 101, 110).encode(), NOW)
        recording.on_snapshot("BTCUSDT", snapshot(200).encode(), NOW)
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(depth_update("BTCUSDT", 201, 201).encode(), NOW)

    assert gaps(tmp_path / "tape") == [("BTCUSDT", 111, 200)]


def test_clock_stepping_back_keeps_the_tape_ordered_and_the_real_receive_time(
    tmp_path: Path,
) -> None:
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(trade("BTCUSDT", 1).encode(), NOW)
    with Recording.open(tmp_path / "tape", SYMBOLS) as recording:
        recording.on_message(trade("BTCUSDT", 2).encode(), NOW - 1000)

    assert {r.timestamp_ns for r in read_tape(tmp_path / "tape")} == {NOW}
    assert [r.receive_ts_ns for r in records(tmp_path / "tape")] == [
        NOW,
        NOW,
        NOW - 1000,
        NOW - 1000,
    ]


def test_second_recorder_on_the_same_tape_is_refused(tmp_path: Path) -> None:
    with (
        Recording.open(tmp_path / "tape", SYMBOLS),
        pytest.raises(RuntimeError, match="another recorder"),
        Recording.open(tmp_path / "tape", SYMBOLS),
    ):
        pass
