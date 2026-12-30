"""The measured numbers that the README, the benchmark page and the design doc show.

`docs/benchmarks/results.json` is the only place to change one. A result that is null has not been
measured yet, and the documents say so.
"""

import statistics
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Laptop(_Model):
    cpu: str
    memory: str
    operating_system: str
    governor: str
    compiler: str
    build: str


class LaptopRun(_Model):
    measured_on: date
    commit: str
    is_laptop_quiet: bool
    note: str | None


class EngineThroughput(_Model):
    one_thread: float
    ring: float
    mutex: float
    one_thread_from_tape: float


class Engine(LaptopRun):
    records: int
    commands_per_second: int
    records_per_second: EngineThroughput
    ring_match_p99_us: float
    ring_engine_p99_us: float
    mutex_match_p99_us: float
    mutex_engine_p99_us: float


class LiveEngines(LaptopRun):
    """Records per second."""

    records: int
    both_symbols: float
    btcusdt: float
    ethusdt: float


class Backtest(LaptopRun):
    symbol: str
    days: int
    records: int
    seconds: float

    @property
    def records_per_second(self) -> float:
        return self.records / self.seconds


class CrashLoop(LaptopRun):
    rebuilds: int
    median_seconds: float
    longest_seconds: float
    empty_tape_seconds: float
    last_tape_seconds: float
    last_tape_records: int

    @property
    def seconds_per_million_records(self) -> float:
        return (self.last_tape_seconds - self.empty_tape_seconds) / self.last_tape_records * 1e6


class Tools(_Model):
    measured_on: str
    is_laptop_quiet: bool
    tape_records: int
    import_seconds: float
    coverage_seconds: float


class SymbolCoverage(_Model):
    symbol: str
    recorded_hours: int
    covered_hours: int
    complete_percent: float
    gaps: int


class Coverage(_Model):
    first_day: date
    last_day: date
    symbols: list[SymbolCoverage]


class LoadStep(_Model):
    orders_per_second: float
    seconds: int
    acks_per_second: float
    refused_per_second: float
    p50_ms: float | None
    p99_ms: float | None
    """Of all Orders that were not refused. None if it was never reached."""
    refusal_p99_ms: float | None
    """From the send to the refusal. None if none was refused."""
    sent_late_p99_ms: float
    settled_after_seconds: int
    gateway_cpus: float
    database_cpus: float
    simulator_cpus: float
    ledger_cpus: float


class SubmitLimit(_Model):
    sent: int
    taken: int
    allowed: int
    refused: int


class LoadTest(_Model):
    measured_on: date
    gateway: str
    """What tells the measured version from the others, as the end of a sentence."""
    bots: int
    goal_orders_per_second: float
    goal_p99_ms: float
    knee: tuple[float, float]
    """The highest rate within the goal for p99, and the next one tried, which was not."""
    steady: LoadStep
    overload: LoadStep
    search: list[LoadStep]
    limit: SubmitLimit
    foreign_requests_refused: int
    own_lists_checked: int
    overload_fills_late_seconds: float | None
    """The longest time from a fill to the gateway's record of it. None if not measured."""

    @property
    def last_step_within_goal(self) -> LoadStep:
        return next(step for step in self.search if step.orders_per_second == self.knee[0])


class ChaosRun(_Model):
    scenario: str
    orders: int
    fills: int
    orders_under_way: int
    faults: int
    recovery_seconds: list[float] | None
    """One per fault. None if not measured yet."""
    duplicate_fills: int
    differences: int


class ChaosTarget(_Model):
    measured_on: date
    runs: list[ChaosRun]

    @property
    def has_recoveries(self) -> bool:
        return any(run.recovery_seconds for run in self.runs)

    def recoveries(self, scenario: str) -> list[float]:
        """Of every run of the scenario, empty if not measured yet."""
        return [
            seconds
            for run in self.runs
            if run.scenario == scenario
            for seconds in run.recovery_seconds or []
        ]


class Chaos(_Model):
    compose: ChaosTarget
    kind: ChaosTarget | None


class RealismNight(_Model):
    night: str
    orders: int
    judging_orders: int
    mismatch_proportional: float
    mismatch_pessimistic: float
    stretches_proportional: int
    stretches_pessimistic: int
    fill_seconds_testnet: float
    fill_seconds_proportional: float
    fill_seconds_pessimistic: float


class Results(_Model):
    laptop: Laptop
    stack_machine: str
    engine: Engine
    live_engines: LiveEngines
    backtest_day: Backtest
    backtest_week: Backtest | None
    crash_loop: CrashLoop
    tools: Tools
    coverage: Coverage | None
    load_tests: list[LoadTest]
    """Oldest first. The documents quote the last one, and the page has a table of each."""
    chaos: Chaos
    realism: list[RealismNight]

    @property
    def load_test(self) -> LoadTest:
        return self.load_tests[-1]


def load_results(path: Path) -> Results:
    return Results.model_validate_json(path.read_bytes())


def median_and_longest(seconds: Sequence[float]) -> str:
    return f"{statistics.median(seconds):.1f} s, {max(seconds):.1f} s"
