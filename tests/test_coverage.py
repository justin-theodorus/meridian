from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fake_binance import depth_update, snapshot
from market_tape import BTC, ETH, bid, gap, trade, update, write_market_tape
from market_tape import snapshot as book_snapshot

from meridian.coverage import RecordedGap, SymbolDay, TimeRange, measure_coverage
from meridian.coverage.__main__ import main
from meridian.marketdata import MarketRecord, RawMessage, Side
from meridian.recorder import Recording

LEVEL = bid("100", "1")


def at(time: str, day: int = 1) -> int:
    """Nanoseconds of a time in December 2026, UTC."""
    moment = datetime.fromisoformat(f"2026-12-{day:02}T{time}").replace(tzinfo=UTC)
    return int(moment.timestamp()) * 10**9


def updates(start: int, end: int, symbol: str = BTC) -> list[tuple[int, MarketRecord]]:
    """A book update every minute from start until end."""
    return [(ts, update(LEVEL, symbol=symbol)) for ts in range(start, end, 60 * 10**9)]


def report(tape: Path, records: list[tuple[int, MarketRecord]]) -> list[SymbolDay]:
    return list(measure_coverage(write_market_tape(tape, sorted(records, key=lambda r: r[0]))))


def test_day_without_gaps_is_one_complete_range(tmp_path: Path) -> None:
    start, end = at("10:15:00"), at("12:30:00")

    [day] = report(tmp_path, [(start, book_snapshot(LEVEL)), *updates(start, end + 1)])

    assert (day.symbol, day.day) == (BTC, date(2026, 12, 1))
    assert day.recorded == TimeRange(start, end + 1)
    assert day.complete == (day.recorded,)
    assert day.gaps == ()
    assert (day.covered_hours, day.recorded_hours) == (3, 3)
    assert day.complete_share == 1


def test_gap_breaks_the_range_from_the_last_update_to_the_next_snapshot(tmp_path: Path) -> None:
    lost, found, resynced = at("10:20:00"), at("10:30:00"), at("10:40:00")

    [day] = report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            *updates(at("10:00:00"), lost + 1),
            (found, gap()),
            (resynced, book_snapshot(LEVEL)),
            *updates(resynced, at("11:00:00")),
        ],
    )

    assert day.complete == (
        TimeRange(at("10:00:00"), lost),
        TimeRange(resynced, at("10:59:00") + 1),
    )
    assert day.gaps == (RecordedGap(3, 9, lost, resynced),)
    assert day.complete_share == pytest.approx(39 / 59)


def test_hour_is_covered_when_its_gap_was_recovered_before_it_ended(tmp_path: Path) -> None:
    [day] = report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            *updates(at("10:00:00"), at("10:20:00")),
            (at("10:30:00"), gap()),
            (at("10:40:00"), book_snapshot(LEVEL)),
            *updates(at("10:40:00"), at("11:50:00")),
            (at("13:10:00"), gap()),
            (at("13:11:00"), book_snapshot(LEVEL)),
            *updates(at("13:11:00"), at("14:30:00")),
        ],
    )

    # 11:00 and 12:00 ended without a book; 10:00 and 13:00 had it back.
    assert (day.covered_hours, day.recorded_hours) == (3, 5)


def test_gap_that_was_never_recovered_lasts_until_the_symbols_last_record(tmp_path: Path) -> None:
    [day] = report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            (at("10:01:00"), gap()),
            (at("10:02:00"), gap()),
            # Not usable without a snapshot.
            (at("10:03:00"), update(LEVEL)),
            (at("11:30:00"), trade(Side.BUY, "100", "1")),
        ],
    )

    assert day.complete == ()
    assert day.gaps == (RecordedGap(3, 9, at("10:00:00"), None),) * 2
    assert (day.covered_hours, day.recorded_hours) == (0, 2)


def test_outage_over_midnight_is_reported_on_both_days(tmp_path: Path) -> None:
    days = report(
        tmp_path,
        [
            (at("22:00:00"), book_snapshot(LEVEL)),
            (at("02:30:00", day=2), gap()),
            (at("02:31:00", day=2), book_snapshot(LEVEL)),
            *updates(at("02:31:00", day=2), at("03:10:00", day=2)),
        ],
    )

    [outage] = {each for day in days for each in day.gaps}
    assert [(day.day.day, day.gaps) for day in days] == [(1, (outage,)), (2, (outage,))]
    assert [(day.covered_hours, day.recorded_hours) for day in days] == [(0, 2), (2, 4)]
    assert days[0].recorded.end_ns == days[1].recorded.start_ns == at("00:00:00", day=2)


def test_restart_without_a_gap_is_incomplete_until_its_snapshot(tmp_path: Path) -> None:
    [day] = report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            (at("10:01:00"), book_snapshot(LEVEL)),
            (at("10:01:03"), book_snapshot(LEVEL)),
            (at("10:01:04"), update(LEVEL)),
        ],
    )

    # The one 3 seconds after the last is a snapshot of a book still in sync.
    assert day.complete == (TimeRange(at("10:01:00"), at("10:01:04") + 1),)


def test_book_that_stopped_while_trades_went_on_is_incomplete(tmp_path: Path) -> None:
    [day] = report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            (at("10:30:00"), update(LEVEL)),
            (at("10:50:00"), trade(Side.BUY, "100", "1")),
        ],
    )

    assert day.complete == (TimeRange(at("10:00:00"), at("10:30:00")),)
    assert (day.covered_hours, day.recorded_hours) == (0, 1)


def test_symbols_are_reported_apart_over_the_time_each_was_recorded(tmp_path: Path) -> None:
    eth_start = at("11:00:00")
    days = report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            *updates(at("10:00:00"), at("12:00:00")),
            (eth_start, book_snapshot(LEVEL, symbol=ETH)),
            *updates(eth_start, at("12:00:00"), symbol=ETH),
            (at("11:30:30"), gap()),
            (at("11:30:31"), book_snapshot(LEVEL)),
        ],
    )

    assert [(day.symbol, len(day.gaps), day.recorded_hours) for day in days] == [
        (BTC, 1, 2),
        (ETH, 0, 1),
    ]


def test_recorders_own_tape_across_a_restart(tmp_path: Path) -> None:
    second = 10**9
    start = at("10:00:00")
    tape = tmp_path / "tape"
    with Recording.open(tape, [BTC]) as recording:
        recording.on_message(depth_update(BTC, 100, 100).encode(), start)
        recording.on_snapshot(BTC, snapshot(100).encode(), start + second)
        recording.on_message(depth_update(BTC, 101, 101).encode(), start + 2 * second)
    with Recording.open(tape, [BTC]) as recording:
        recording.on_message(depth_update(BTC, 111, 114).encode(), start + 60 * second)
        recording.on_snapshot(BTC, snapshot(112).encode(), start + 61 * second)

    [day] = measure_coverage(tape)

    assert day.gaps == (RecordedGap(102, 110, start + 2 * second, start + 61 * second),)
    assert day.complete[0] == TimeRange(start + second, start + 2 * second)


def test_command_prints_ranges_gaps_and_the_share_of_covered_hours(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report(
        tmp_path,
        [
            (at("10:00:00"), book_snapshot(LEVEL)),
            (at("11:20:00"), gap()),
            (at("11:30:00"), book_snapshot(LEVEL)),
            (at("11:40:00"), gap()),
        ],
    )

    assert main([str(tmp_path)]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "BTCUSDT 2026-12-01 UTC, recorded 10:00:00.000 to 11:40:00.000",
        "  Gap       10:00:00.000 to 11:30:00.000  Venue sequences 3 to 9",
        "  Gap       11:30:00.000 to not resynced  Venue sequences 3 to 9",
        "  hours covered 0 of 2 (0.0%), complete 0.000% of the time",
        "",
        "BTCUSDT total: hours covered 0 of 2 (0.0%), complete 0.000% of the time",
    ]


def test_command_cuts_an_outage_over_midnight_to_each_day(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report(
        tmp_path,
        [
            (at("23:00:00"), book_snapshot(LEVEL)),
            (at("00:30:00", day=2), gap()),
            (at("00:31:00", day=2), book_snapshot(LEVEL)),
        ],
    )

    main([str(tmp_path)])

    assert [line for line in capsys.readouterr().out.splitlines() if "Gap" in line] == [
        "  Gap       23:00:00.000 to 24:00:00.000  Venue sequences 3 to 9",
        "  Gap       00:00:00.000 to 00:31:00.000  Venue sequences 3 to 9",
    ]


def test_command_refuses_a_tape_without_market_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_market_tape(tmp_path / "raw", [(0, RawMessage(0, b"{}"))])

    assert main([str(tmp_path / "raw")]) == 1
    assert main([str(tmp_path / "missing")]) == 1
    assert "no market data" in capsys.readouterr().err
