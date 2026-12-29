"""What a run found, kept as one JSON file per run and as a table over all of them."""

import statistics
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from pydantic import AwareDatetime, BaseModel

REPORT_FILE = "report.md"


class FaultResult(BaseModel):
    what: str
    struck_at: AwareDatetime
    orders_under_way: int
    """Saved but not acknowledged by the Venue, or filled but not booked, when the fault struck."""
    recovery_seconds_by_venue: dict[str, float | None] | None = None
    """For each Venue, from the start of the repair until a fill of an Order submitted there after
    it was booked. None for a Venue where that did not happen before the round ended, and for all
    of them in files from before this was measured per Venue."""

    @property
    def recovery_seconds(self) -> float | None:
        """That of the slowest Venue. None if one did not recover, or none was measured."""
        times = (self.recovery_seconds_by_venue or {}).values()
        seconds = [each for each in times if each is not None]
        return max(seconds) if seconds and len(seconds) == len(times) else None

    @property
    def unrecovered_venues(self) -> list[str]:
        times = self.recovery_seconds_by_venue or {}
        return [venue for venue, seconds in times.items() if seconds is None]


class RunResult(BaseModel):
    scenario: str
    target: str
    """The stack and the markets it ran on, as whoever started the run named them."""
    machine: str
    started_at: AwareDatetime
    ended_at: AwareDatetime
    venues: list[str]
    bots: int
    submits: int
    orders: int
    orders_by_status: dict[str, int]
    fills: int
    faults: list[FaultResult]
    duplicate_fills: list[str]
    differences: list[str]
    """Between the Ledger and the Venue, or the gateway."""
    problems: list[str]
    """Whatever else fails the run, such as an Order that was lost or never ended."""

    @property
    def orders_under_way(self) -> int:
        return sum(fault.orders_under_way for fault in self.faults)

    @property
    def is_passed(self) -> bool:
        return not (self.duplicate_fills or self.differences or self.problems)


def save_result(result: RunResult, directory: Path) -> Path:
    """Add the run to the directory, and write the report over every run in it."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{result.started_at:%Y%m%dT%H%M%SZ}-{result.scenario}.json"
    path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    runs = [
        RunResult.model_validate_json(each.read_bytes())
        for each in sorted(directory.glob("*.json"))
    ]
    (directory / REPORT_FILE).write_text(render_report(runs), encoding="utf-8")
    return path


def render_report(runs: Sequence[RunResult]) -> str:
    """The table for the benchmark page. Runs on different targets are never added together."""
    sections = [
        _render_target(target, [run for run in runs if run.target == target])
        for target in sorted({run.target for run in runs})
    ]
    return "\n".join(["# Chaos runs", "", *sections])


def _render_target(target: str, runs: Sequence[RunResult]) -> str:
    rows = [
        (
            f"{run.started_at:%Y-%m-%d %H:%M}",
            run.scenario,
            ", ".join(run.venues),
            f"{sum(fault.orders_under_way > 0 for fault in run.faults)} of {len(run.faults)}",
            run.submits,
            run.orders,
            run.orders_under_way,
            run.fills,
            len(run.duplicate_fills),
            len(run.differences),
            _recovery(run),
            "pass" if run.is_passed else "FAIL",
        )
        for run in runs
    ]
    header = (
        *("Started (UTC)", "Scenario", "Venues", "Faults mid-order", "Submits", "Orders"),
        *("Orders under way", "Fills"),
        *(
            "Duplicate fills",
            "Differences",
            "Recovery of the slowest Venue, median and longest",
            "Result",
        ),
    )
    duplicates = sum(len(run.duplicate_fills) for run in runs)
    differences = sum(len(run.differences) for run in runs)
    return "\n".join(
        [
            f"## {target}",
            "",
            f"{duplicates} duplicate fills and {differences} differences between the Ledger and "
            f"the Venue over {sum(run.orders for run in runs)} Orders and "
            f"{sum(run.fills for run in runs)} fills in {len(runs)} runs, "
            f"{sum(run.is_passed for run in runs)} of which passed.",
            "",
            *(_row(cells) for cells in (header, ["---"] * len(header), *rows)),
            "",
            "Orders under way had not been acknowledged by the Venue, or had a fill that was not "
            "booked, when a fault struck. Recovery is from the start of the repair until a fill "
            "of a new Order at the slowest Venue was booked. A submit without an Order was "
            "refused, for example by the submit limit, or got no answer.",
            "",
            f"Machines: {', '.join(sorted({run.machine for run in runs}))}",
            "",
        ]
    )


def _recovery(run: RunResult) -> str:
    if not run.faults:
        return "not measured"
    if any(fault.recovery_seconds_by_venue is None for fault in run.faults):
        return "left out, not measured per Venue"
    seconds = [fault.recovery_seconds for fault in run.faults if fault.recovery_seconds is not None]
    failures = Counter(venue for fault in run.faults for venue in fault.unrecovered_venues)
    return "; ".join(
        [
            *([f"{statistics.median(seconds):.1f} s, {max(seconds):.1f} s"] if seconds else []),
            *(
                f"{venue} did not recover from {count} of {len(run.faults)}"
                for venue, count in sorted(failures.items())
            ),
        ]
    )


def _row(cells: Sequence[object]) -> str:
    return "| " + " | ".join(str(cell).replace("|", "\\|") for cell in cells) + " |"
