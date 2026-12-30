"""Every number and table that a document can show, by the name of its marker."""

from meridian.benchmarks._results import Results
from meridian.benchmarks._tables import tables
from meridian.benchmarks._wording import (
    NOT_MEASURED,
    chaos_totals,
    median_and_max,
    millions,
    ms,
)


def facts(results: Results) -> dict[str, str]:
    blocks = {name: f"\n\n{text}\n\n" for name, text in tables(results).items()}
    return {**_load_numbers(results), **_other_numbers(results), **blocks}


def _seconds(value: float | None) -> str:
    return NOT_MEASURED if value is None else f"{value:g} seconds"


def _load_numbers(results: Results) -> dict[str, str]:
    load = results.load_test
    knee = load.last_step_within_goal
    cpu_seconds = knee.gateway_cpus / knee.orders_per_second
    return {
        "load.bots": f"{load.bots:,}",
        "load.goal": f"{load.goal_orders_per_second:g}",
        "load.knee": f"{load.knee[0]:g} and {load.knee[1]:g}",
        "load.within-goal": f"{load.knee[0]:g}",
        "load.steady-rate": f"{load.steady.orders_per_second:g}",
        "load.steady-minutes": f"{load.steady.seconds / 60:g}",
        "load.overload-acks": f"{load.overload.acks_per_second:g}",
        "load.overload-minutes": f"{load.overload.seconds / 60:g}",
        "load.overload-p50": ms(load.overload.p50_ms),
        "load.refusal-p99": ms(load.overload.refusal_p99_ms),
        "load.fills-late": _seconds(load.overload_fills_late_seconds),
        "load.fills-late-before": _seconds(results.load_tests[-2].overload_fills_late_seconds),
        "load.collapse-acks": f"{results.load_tests[0].overload.acks_per_second:g}",
        "load.limit-sent": f"{load.limit.sent:,}",
        "load.limit-taken": f"{load.limit.taken:,}",
        "load.limit-allowed": f"{load.limit.allowed:,}",
        "load.limit-refused": f"{load.limit.refused:,}",
        "load.foreign-refused": f"{load.foreign_requests_refused:,}",
        "load.own-lists": f"{load.own_lists_checked:,}",
        "load.cpu-per-order": f"{cpu_seconds * 1000:.0f} ms",
        "load.one-cpu-ceiling": f"{1 / cpu_seconds:.0f}",
        "load.cpus-for-goal": f"{load.goal_orders_per_second * cpu_seconds:.1f}",
        "load.seconds-between-orders": f"{load.bots / load.knee[0]:.0f}",
    }


def _other_numbers(results: Results) -> dict[str, str]:
    chaos, loop, day = results.chaos.compose, results.crash_loop, results.backtest_day
    return {
        "stack.machine": results.stack_machine,
        "chaos.totals": chaos_totals(chaos),
        "chaos.gateway": median_and_max(chaos.recoveries("kill-gateway")),
        "chaos.ledger": median_and_max(chaos.recoveries("kill-ledger")),
        "chaos.redpanda": median_and_max(chaos.recoveries("restart-redpanda")),
        "crash.per-million": f"{loop.seconds_per_million_records:.1f} seconds",
        "crash.per-day": f"{loop.seconds_per_million_records * day.records / 1e6:.0f} seconds",
        "backtest.records": f"{day.records / 1e6:.1f} million",
        "backtest.day": f"{day.seconds:g} seconds",
        "backtest.week-estimate": f"{day.seconds / day.days * 7 / 60:.1f} minutes",
        "engine.one-thread": millions(results.engine.records_per_second.one_thread),
        "engine.from-tape": millions(results.engine.records_per_second.one_thread_from_tape),
    }
