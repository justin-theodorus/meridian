"""Print a Tape's coverage report: `python -m meridian.coverage <tape>`."""

import argparse
import sys
from collections.abc import Sequence
from itertools import groupby
from pathlib import Path

from meridian.coverage._measure import SymbolDay, measure_coverage
from meridian.tape import TapeCorruptError


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.coverage",
        description="List a Tape's complete ranges and Gaps per symbol and UTC day.",
        epilog="An hour is covered if the book was complete when it ended, so a Gap that a "
        "snapshot recovered within the hour does not count against it. The complete time does "
        "leave such a Gap out.",
    )
    parser.add_argument("tape", type=Path, help="Tape directory")
    options = parser.parse_args(arguments)
    try:
        days = measure_coverage(options.tape)
    except (OSError, TapeCorruptError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    if not days:
        print(f"{options.tape} holds no market data", file=sys.stderr)
        return 1
    for day in days:
        _print_day(day)
    for symbol, of_symbol in groupby(days, key=lambda day: day.symbol):
        print(f"{symbol} total: {_shares(list(of_symbol))}")
    return 0


def _print_day(day: SymbolDay) -> None:
    def clamped(timestamp_ns: int) -> str:
        # A Gap can last over midnight, so its times are cut to this day like the ranges.
        recorded = day.recorded
        return _time(min(max(timestamp_ns, recorded.start_ns), recorded.end_ns), day.start_ns)

    print(
        f"{day.symbol} {day.day} UTC, "
        f"recorded {clamped(day.recorded.start_ns)} to {clamped(day.recorded.end_ns)}"
    )
    lines = [
        (each.start_ns, f"  complete  {clamped(each.start_ns)} to {clamped(each.end_ns)}")
        for each in day.complete
    ]
    for gap in day.gaps:
        until = "not resynced" if gap.resynced_ns is None else clamped(gap.resynced_ns)
        lines.append(
            (
                gap.last_book_ns,
                f"  Gap       {clamped(gap.last_book_ns)} to {until}  "
                f"Venue sequences {gap.first_venue_sequence} to {gap.last_venue_sequence}",
            )
        )
    for _, line in sorted(lines, key=lambda each: each[0]):
        print(line)
    print(f"  {_shares([day])}\n")


def _shares(days: Sequence[SymbolDay]) -> str:
    covered = sum(day.covered_hours for day in days)
    hours = sum(day.recorded_hours for day in days)
    complete = sum(day.complete_ns for day in days) / sum(day.recorded.duration_ns for day in days)
    return (
        f"hours covered {covered} of {hours} ({covered / hours:.1%}), "
        f"complete {complete:.3%} of the time"
    )


def _time(timestamp_ns: int, day_start_ns: int) -> str:
    """The time of day, which is 24:00 at the day's end."""
    seconds, ns = divmod(timestamp_ns - day_start_ns, 10**9)
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}.{ns // 10**6:03}"


if __name__ == "__main__":
    sys.exit(main())
