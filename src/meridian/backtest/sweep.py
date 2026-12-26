"""Runs one Backtest per combination of a parameter grid, in parallel processes."""

import itertools
import json
import multiprocessing
import os
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

from meridian.backtest.loading import load_strategy
from meridian.backtest.results import BacktestSummary, summary_frame
from meridian.backtest.runner import (
    DEFAULT_SAMPLE_INTERVAL_NS,
    NO_FEES,
    TapePosition,
    check_timer_interval,
    run_backtest,
)
from meridian.engine import FeeRates, QueueModel

SWEEP_FILE = "sweep.parquet"


class InvalidSweepError(ValueError):
    """The grid does not name runs that the strategy can do."""


@dataclass(frozen=True, slots=True)
class _RunSpec:
    """What a process needs to do one run. Everything in it can be pickled."""

    strategy: str
    params: Mapping[str, Any]
    tape: Path
    symbols: tuple[str, ...]
    directory: Path
    start: TapePosition | None
    until: TapePosition | None
    queue_model: QueueModel
    # FeeRates itself cannot be pickled.
    maker_fee_rate: int
    taker_fee_rate: int
    latency_ns: int
    sample_interval_ns: int


def run_sweep(
    strategy: str,
    grid: Mapping[str, Sequence[Any]],
    tape: str | os.PathLike[str],
    symbols: Collection[str],
    directory: Path,
    *,
    params: Mapping[str, Any] | None = None,
    processes: int | None = None,
    start: TapePosition | None = None,
    until: TapePosition | None = None,
    queue_model: QueueModel = QueueModel.PROPORTIONAL,
    fee_rates: FeeRates = NO_FEES,
    latency_ns: int = 0,
    sample_interval_ns: int = DEFAULT_SAMPLE_INTERVAL_NS,
) -> pl.DataFrame:
    """Run `strategy`, named `module:Class`, once per combination of the grid's values.

    `params` are the arguments that every run shares, and the other options are those of
    `run_backtest`. At most `processes` runs are in progress at once, by default one per CPU.

    Each run writes its results to a numbered directory in `directory`, in the order of the grid
    with the last parameter changing fastest. The returned table has each run's summary in one
    row, after its `run` directory and its `swept` values as JSON, and is also written to
    `sweep.parquet` after the last run. When a run fails, its error is raised and there is no
    table, but the runs that finished keep their results.

    Raises InvalidSweepError before any run if the strategy refuses one of the combinations, and
    FileExistsError rather than replace earlier results.
    """
    if processes is not None and processes < 1:
        raise ValueError("processes must be at least 1")
    shared = params or {}
    swept = _combinations(grid, shared)
    combinations = [{**shared, **values} for values in swept]
    for combination in combinations:
        _check_combination(strategy, combination)
    if directory.exists():
        raise FileExistsError(f"{directory} already exists")

    digits = len(str(len(combinations)))
    names = [f"{number:0{digits}}" for number in range(1, len(combinations) + 1)]
    specs = [
        _RunSpec(
            strategy=strategy,
            params=combination,
            tape=Path(tape),
            symbols=tuple(symbols),
            directory=directory / name,
            start=start,
            until=until,
            queue_model=queue_model,
            maker_fee_rate=fee_rates.maker,
            taker_fee_rate=fee_rates.taker,
            latency_ns=latency_ns,
            sample_interval_ns=sample_interval_ns,
        )
        for name, combination in zip(names, combinations, strict=True)
    ]
    summaries = _run_all(specs, processes or os.process_cpu_count() or 1)
    table = pl.concat([summary_frame(summary) for summary in summaries]).select(
        pl.Series("run", names),
        # A summary has the parameters of dataclass strategies only.
        pl.Series("swept", [json.dumps(values) for values in swept]),
        pl.all(),
    )
    table.write_parquet(directory / SWEEP_FILE)
    return table


def _combinations(
    grid: Mapping[str, Sequence[Any]], params: Mapping[str, Any]
) -> list[dict[str, Any]]:
    if not grid:
        raise InvalidSweepError("A sweep needs at least one parameter with values")
    for name, values in grid.items():
        if not isinstance(values, Sequence) or isinstance(values, str) or not values:
            raise InvalidSweepError(f"{name} needs a list of values")
        if name in params:
            raise InvalidSweepError(f"{name} is both swept and fixed")
    return [dict(zip(grid, values, strict=True)) for values in itertools.product(*grid.values())]


def _check_combination(strategy: str, params: Mapping[str, Any]) -> None:
    try:
        # Its TypeError would otherwise come from the process, or after the last run.
        json.dumps(params)
        check_timer_interval(load_strategy(strategy, params))
    except (TypeError, ValueError) as error:
        raise InvalidSweepError(str(error)) from error


def _run_all(specs: Sequence[_RunSpec], processes: int) -> list[BacktestSummary]:
    # polars does not survive a fork. A process does one run only, because a strategy may keep
    # state in its class or module that would change the next run.
    with ProcessPoolExecutor(
        max_workers=min(processes, len(specs)),
        mp_context=multiprocessing.get_context("spawn"),
        max_tasks_per_child=1,
    ) as pool:
        return list(pool.map(_run, specs))


def _run(spec: _RunSpec) -> BacktestSummary:
    result = run_backtest(
        load_strategy(spec.strategy, spec.params),
        spec.tape,
        spec.symbols,
        start=spec.start,
        until=spec.until,
        queue_model=spec.queue_model,
        fee_rates=FeeRates(maker=spec.maker_fee_rate, taker=spec.taker_fee_rate),
        latency_ns=spec.latency_ns,
        sample_interval_ns=spec.sample_interval_ns,
    )
    result.write(spec.directory)
    return result.summary
