"""The tables, by the name of their marker."""

from collections.abc import Sequence

from meridian.benchmarks._claims import Claim, claims
from meridian.benchmarks._results import (
    Backtest,
    ChaosTarget,
    Coverage,
    CrashLoop,
    Engine,
    Laptop,
    LaptopRun,
    LiveEngines,
    LoadStep,
    LoadTest,
    RealismNight,
    Results,
    Tools,
    median_and_longest,
)
from meridian.benchmarks._wording import NOT_MEASURED, laptop, millions, ms

_NOT_YET = "> **Not measured yet.** This section gets its numbers when the run is done."


def tables(results: Results) -> dict[str, str]:
    kind, coverage = results.chaos.kind, results.coverage
    return {
        "claims": _claims(claims(results)),
        "claims.pending": _pending(results),
        "laptop": _laptop(results.laptop),
        "engine": _engine(results.engine),
        "live-engines": _live_engines(results.live_engines),
        "backtests": _backtests(results.backtest_day, results.backtest_week),
        "crash-loop": _crash_loop(results.crash_loop),
        "tools": _tools(results.tools),
        "coverage": _NOT_YET if coverage is None else _coverage(coverage),
        "load-tests": "\n\n".join(_load_test(each) for each in results.load_tests),
        "cpu-per-order": _cpu_per_order(results.load_test.last_step_within_goal),
        "chaos.compose": _chaos(results.chaos.compose),
        "chaos.recovery-chart": _recovery_chart(results.chaos.compose),
        "chaos.kind": _NOT_YET if kind is None else _chaos(kind),
        "realism": _realism(results.realism),
    }


def _laptop(machine: Laptop) -> str:
    return _table(
        ("", ""),
        [
            ("CPU", machine.cpu),
            ("Memory", machine.memory),
            ("Operating system", machine.operating_system),
            ("CPU governor", machine.governor),
            ("Compiler", machine.compiler),
            ("Build", machine.build),
        ],
    )


def _engine(engine: Engine) -> str:
    speed = engine.records_per_second
    return (
        _table(
            ("", "Records a second", "p99 match latency", "of that, inside the engine"),
            [
                ("Engine alone, records in memory", millions(speed.one_thread), "", ""),
                (
                    "Engine alone, reading the Tape from disk",
                    millions(speed.one_thread_from_tape),
                    "",
                    "",
                ),
                (
                    "Behind the lock-free ring",
                    millions(speed.ring),
                    f"{engine.ring_match_p99_us:g} µs",
                    f"{engine.ring_engine_p99_us:g} µs",
                ),
                (
                    "Behind the queue with a lock",
                    millions(speed.mutex),
                    f"{engine.mutex_match_p99_us:g} µs",
                    f"{engine.mutex_engine_p99_us:g} µs",
                ),
            ],
        )
        + f"\n\n{_provenance(engine)} Throughput is over the first {engine.records:,} market "
        f"records of a recorded day. Latency is at {engine.commands_per_second:,} commands a "
        "second."
    )


def _live_engines(live: LiveEngines) -> str:
    return (
        _table(
            ("Market data", "Records a second"),
            [
                ("BTCUSDT and ETHUSDT, one engine each", millions(live.both_symbols)),
                ("BTCUSDT alone", millions(live.btcusdt)),
                ("ETHUSDT alone", millions(live.ethusdt)),
            ],
        )
        + f"\n\n{_provenance(live)}"
    )


def _crash_loop(loop: CrashLoop) -> str:
    return (
        _table(
            ("", ""),
            [
                ("Rebuilds after a kill, all identical", str(loop.rebuilds)),
                ("Median time to answer again", f"{loop.median_seconds:g} s"),
                ("Longest", f"{loop.longest_seconds:g} s"),
                ("With an empty Tape", f"{loop.empty_tape_seconds:g} s"),
                (
                    f"With the last Tape, {loop.last_tape_records:,} records",
                    f"{loop.last_tape_seconds:g} s",
                ),
            ],
        )
        + f"\n\n{_provenance(loop)}"
    )


def _tools(tools: Tools) -> str:
    return _table(
        ("One imported day, both symbols", ""),
        [
            ("Tape records", f"{tools.tape_records:,}"),
            ("Import of the downloaded day", f"{tools.import_seconds:g} s"),
            ("Coverage report", f"{tools.coverage_seconds:g} s"),
        ],
    ) + (
        f"\n\nMeasured on {tools.measured_on}, on a laptop that was "
        f"{laptop(tools.is_laptop_quiet)}."
    )


def _coverage(coverage: Coverage) -> str:
    return (
        _table(
            ("Symbol", "Hours covered", "Complete time", "Gaps"),
            [
                (
                    each.symbol,
                    f"{each.covered_hours} of {each.recorded_hours}",
                    f"{each.complete_percent:g}%",
                    str(each.gaps),
                )
                for each in coverage.symbols
            ],
        )
        + f"\n\nFrom {coverage.first_day} to {coverage.last_day}."
    )


def _realism(nights: list[RealismNight]) -> str:
    return _table(
        ("", *(night.night for night in nights)),
        [
            ("Orders compared", *(f"{night.orders:,}" for night in nights)),
            (
                "Of these, waited in both markets",
                *(str(night.judging_orders) for night in nights),
            ),
            (
                "Median time to fill, testnet",
                *(f"{night.fill_seconds_testnet:g} s" for night in nights),
            ),
            (
                "Median time to fill, proportional model",
                *(f"{night.fill_seconds_proportional:g} s" for night in nights),
            ),
            (
                "Median time to fill, pessimistic model",
                *(f"{night.fill_seconds_pessimistic:g} s" for night in nights),
            ),
            (
                "Mismatch, proportional model",
                *(f"{night.mismatch_proportional:.4f}" for night in nights),
            ),
            (
                "Mismatch, pessimistic model",
                *(f"{night.mismatch_pessimistic:.4f}" for night in nights),
            ),
            (
                "Stretches won, proportional to pessimistic",
                *(
                    f"{night.stretches_proportional} to {night.stretches_pessimistic}"
                    for night in nights
                ),
            ),
        ],
    )


def _claims(rows: list[Claim]) -> str:
    return _table(
        ("What is claimed", "Measured", "How it is measured"),
        [
            (
                claim.text,
                f"[{claim.number}](docs/benchmarks.md#{claim.section})",
                f"[code]({claim.harness})",
            )
            for claim in rows
        ],
    )


def _pending(results: Results) -> str:
    runs: list[LaptopRun] = [
        results.engine,
        results.live_engines,
        results.backtest_day,
        results.crash_loop,
    ]
    waiting = [
        text
        for is_waiting, text in (
            (
                any(not run.is_laptop_quiet for run in runs) or not results.tools.is_laptop_quiet,
                "a repeat of every number marked as measured on a busy laptop",
            ),
            (results.coverage is None, "the recorder's coverage over 7 days"),
            (results.backtest_week is None, "a Backtest over those 7 days"),
            (
                any(run.recovery_seconds is None for run in results.chaos.compose.runs),
                "the time to recover from each fault",
            ),
            (results.chaos.kind is None, "chaos runs that kill Kubernetes pods"),
        )
        if is_waiting
    ]
    if not waiting:
        return "Nothing is waiting to be measured."
    return "\n".join(["Still to come:", "", *(f"- {each}" for each in waiting)])


def _backtests(day: Backtest, week: Backtest | None) -> str:
    header = ("Tape", "Market records", "Time", "Records a second")
    rows = [
        (
            f"{run.days} day{'s' if run.days > 1 else ''} of {run.symbol}",
            f"{run.records:,}",
            f"{run.seconds:g} s",
            millions(run.records_per_second),
        )
        for run in (day, week)
        if run is not None
    ]
    if week is None:
        rows.append(("7 days of BTCUSDT from the recorder", NOT_MEASURED, "", ""))
    notes = [_provenance(run) for run in (day, week) if run is not None]
    return _table(header, rows) + "\n\n" + " ".join(notes)


def _load_test(test: LoadTest) -> str:
    steps = sorted([test.steady, test.overload, *test.search], key=lambda s: s.orders_per_second)
    table = _table(
        (
            "Orders a second",
            "Held for",
            "Confirmed a second",
            "Refused a second",
            "p50",
            "p99",
            "Gateway CPUs",
        ),
        [
            (
                f"{step.orders_per_second:g}",
                f"{step.seconds} s",
                f"{step.acks_per_second:g}",
                f"{step.refused_per_second:g}",
                ms(step.p50_ms),
                ms(step.p99_ms),
                f"{step.gateway_cpus:g}",
            )
            for step in steps
        ],
    )
    return f"Measured on {test.measured_on} with {test.bots:,} Bots, {test.gateway}.\n\n{table}"


def _cpu_per_order(step: LoadStep) -> str:
    rate = step.orders_per_second
    return _table(
        ("Service", f"CPUs used at {rate:g} Orders a second", "CPU time per Order"),
        [
            (name, f"{cpus:g}", f"{cpus / rate * 1000:.1f} ms")
            for name, cpus in (
                ("Gateway", step.gateway_cpus),
                ("Gateway's Postgres", step.database_cpus),
                ("Simulator, market data included", step.simulator_cpus),
                ("Ledger", step.ledger_cpus),
            )
        ],
    )


def _chaos(target: ChaosTarget) -> str:
    scenarios = list(dict.fromkeys(run.scenario for run in target.runs))
    rows = []
    for scenario in scenarios:
        runs = [run for run in target.runs if run.scenario == scenario]
        recoveries = target.recoveries(scenario)
        rows.append(
            (
                f"`{scenario}`",
                str(sum(run.faults for run in runs)),
                f"{sum(run.orders for run in runs):,}",
                f"{sum(run.orders_under_way for run in runs):,}",
                f"{sum(run.fills for run in runs):,}",
                str(sum(run.duplicate_fills for run in runs)),
                str(sum(run.differences for run in runs)),
                median_and_longest(recoveries) if recoveries else NOT_MEASURED,
            )
        )
    header = (
        "Scenario",
        "Faults",
        "Orders",
        "Under way when a fault struck",
        "Fills",
        "Placed or booked twice",
        "Differences",
        "Recovery, median and longest",
    )
    return f"{_table(header, rows)}\n\nMeasured on {target.measured_on}."


def _recovery_chart(target: ChaosTarget) -> str:
    if not target.has_recoveries:
        return "> **Recovery times are not measured yet.** Their chart appears here with them."
    return """<picture>
  <source media="(prefers-color-scheme: dark)" srcset="benchmarks/recovery-dark.svg">
  <img alt="Dot chart of the time to recover" src="benchmarks/recovery-light.svg">
</picture>"""


def _provenance(run: LaptopRun) -> str:
    text = (
        f"Measured on {run.measured_on} at commit `{run.commit}`, on a laptop that was "
        f"{laptop(run.is_laptop_quiet)}."
    )
    return f"{text} {run.note}" if run.note else text


def _table(header: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    return "\n".join(
        f"| {' | '.join(cells)} |" for cells in [header, tuple("---" for _ in header), *rows]
    )
