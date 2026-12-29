"""What the README claims, each with its number and where both come from."""

import statistics
from dataclasses import dataclass

from meridian.benchmarks._results import Results
from meridian.benchmarks._wording import NOT_MEASURED, busy, chaos_totals, millions


@dataclass(frozen=True, slots=True)
class Claim:
    """A row of the README's table: what is claimed, the number, and where both come from."""

    text: str
    number: str
    section: str
    harness: str


def claims(results: Results) -> list[Claim]:
    return [*_stack_claims(results), *_laptop_claims(results), *_market_claims(results)]


def _stack_claims(results: Results) -> list[Claim]:
    load, chaos, kind = results.load_test, results.chaos.compose, results.chaos.kind
    gateway = chaos.recoveries("kill-gateway")
    return [
        Claim(
            "No Order is placed twice, and the books match the exchange, while parts of the system "
            "are killed or cut off",
            chaos_totals(chaos),
            "chaos-on-the-stack",
            "src/meridian/chaos/README.md",
        ),
        Claim(
            "Trading goes on soon after the gateway is killed",
            f"{statistics.median(gateway):.1f} s median, {max(gateway):.1f} s at most",
            "chaos-on-the-stack",
            "src/meridian/chaos/README.md",
        ),
        Claim(
            "The same check, with Kubernetes pods killed",
            NOT_MEASURED if kind is None else chaos_totals(kind),
            "chaos-on-kubernetes",
            "src/meridian/chaos/README.md",
        ),
        Claim(
            f"An Order is confirmed within {load.goal_p99_ms:g} ms in 99 of 100 cases, "
            "but only at a low rate",
            f"up to {load.knee[0]:g} Orders a second; the goal of "
            f"{load.goal_orders_per_second:g} was **missed**",
            "load-test",
            "src/meridian/loadtest/README.md",
        ),
        Claim(
            "One Bot cannot reach another's Account, also under load",
            f"{load.foreign_requests_refused:,} of {load.foreign_requests_refused:,} "
            "attempts refused",
            "load-test",
            "src/meridian/loadtest/README.md",
        ),
    ]


def _laptop_claims(results: Results) -> list[Claim]:
    engine, loop = results.engine, results.crash_loop
    day, week = results.backtest_day, results.backtest_week
    return [
        Claim(
            "The C++ engine replays recorded market data fast",
            f"{millions(engine.records_per_second.one_thread)} records a second{busy(engine)}",
            "engine",
            "cpp/benchmarks/README.md",
        ),
        Claim(
            "A lock-free queue in front of the engine beats one with a lock",
            f"p99 {engine.ring_match_p99_us:g} µs against {engine.mutex_match_p99_us:g} µs"
            f"{busy(engine)}",
            "engine",
            "cpp/benchmarks/README.md",
        ),
        Claim(
            "A Backtest of a whole day takes seconds, with a strategy in Python",
            f"{day.seconds:g} s for {day.records:,} records{busy(day)}",
            "backtests",
            "src/meridian/backtest/__main__.py",
        ),
        Claim(
            "The time a Backtest of a week of my own recording takes",
            NOT_MEASURED
            if week is None
            else f"{week.seconds:g} s for {week.records:,} records{busy(week)}",
            "backtests",
            "src/meridian/backtest/__main__.py",
        ),
        Claim(
            "A killed Simulator rebuilds exactly the same state",
            f"{loop.rebuilds} of {loop.rebuilds} times, {loop.median_seconds:g} s median"
            f"{busy(loop)}",
            "rebuilding-the-simulator",
            "tests/test_simulator_crashes.py",
        ),
    ]


def _market_claims(results: Results) -> list[Claim]:
    night, coverage = results.realism[-1], results.coverage
    return [
        Claim(
            "Simulated fills are like those of the real test exchange",
            f"**not well**: a waiting Order fills after {night.fill_seconds_pessimistic:g} s, "
            f"there after {night.fill_seconds_testnet:g} s",
            "realism",
            "src/meridian/realism/README.md",
        ),
        Claim(
            "How much of the market the recorder catches",
            NOT_MEASURED
            if coverage is None
            else ", ".join(
                f"{each.symbol} complete {each.complete_percent:g}% of the time"
                for each in coverage.symbols
            ),
            "coverage",
            "src/meridian/coverage/__main__.py",
        ),
    ]
