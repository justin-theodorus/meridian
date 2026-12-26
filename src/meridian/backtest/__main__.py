"""Run a Backtest: `python -m meridian.backtest <tape> --symbol BTCUSDT --out <directory>`."""

import argparse
import importlib
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from meridian.backtest.results import BacktestResult
from meridian.backtest.runner import EmptyTapeRangeError, TapePosition, run_backtest
from meridian.backtest.strategy import Strategy
from meridian.engine import QueueModel
from meridian.tape import TapeCorruptError

REFERENCE_STRATEGY = "meridian.backtest:JoinBestPrices"


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    if options.out.exists():
        # Checked before the replay, which can take minutes.
        print(f"{options.out} already exists", file=sys.stderr)
        return 1
    try:
        strategy = _load_strategy(options.strategy, options.params)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    try:
        result = run_backtest(
            strategy,
            options.tape,
            options.symbols,
            start=options.start,
            until=options.until,
            queue_model=QueueModel[options.queue_model.upper()],
        )
        result.write(options.out)
    except (EmptyTapeRangeError, OSError, TapeCorruptError) as error:
        print(error, file=sys.stderr)
        return 1
    _print_report(result, options.out)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meridian.backtest",
        description="Run a strategy over a Tape range and write the results as Parquet.",
    )
    parser.add_argument("tape", type=Path, help="Tape directory")
    parser.add_argument(
        "--symbol", dest="symbols", action="append", required=True, help="repeat for several"
    )
    parser.add_argument("--out", type=Path, required=True, help="new directory for the results")
    parser.add_argument(
        "--strategy", default=REFERENCE_STRATEGY, help="module:Class, default: %(default)s"
    )
    parser.add_argument(
        "--params", type=json.loads, default={}, help="JSON object of the strategy's arguments"
    )
    position = "Tape offset or ISO 8601 time with a UTC offset"
    parser.add_argument("--from", dest="start", type=_tape_position, help=position)
    parser.add_argument("--until", type=_tape_position, help=f"{position}, excluded")
    parser.add_argument(
        "--queue-model",
        choices=[model.name.lower() for model in QueueModel],
        default="proportional",
        help="how cancels move a Queue estimate, default: %(default)s",
    )
    return parser


def _tape_position(text: str) -> TapePosition:
    if text.isdecimal():
        return int(text)
    position = datetime.fromisoformat(text)
    if position.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{text} needs a UTC offset, such as {text}Z")
    return position


def _load_strategy(name: str, params: Any) -> Strategy:
    module_name, _, class_name = name.partition(":")
    try:
        strategy_class = getattr(importlib.import_module(module_name), class_name)
        strategy = strategy_class(**params)
    except (ImportError, AttributeError, TypeError) as error:
        raise ValueError(f"Cannot create strategy {name}: {error}") from error
    if not isinstance(strategy, Strategy):
        raise ValueError(f"{name} is not a Strategy")
    return strategy


def _print_report(result: BacktestResult, directory: Path) -> None:
    summary = result.summary
    print(f"strategy       {summary.strategy} on {', '.join(summary.symbols)}")
    print(f"P&L            {summary.pnl} (max drawdown {summary.max_drawdown})")
    print(f"Sharpe         {'n/a' if summary.sharpe is None else f'{summary.sharpe:.2f}'}")
    print(f"turnover       {summary.turnover}")
    fill_ratio = "n/a" if summary.fill_ratio is None else f"{summary.fill_ratio:.1%}"
    print(f"orders         {summary.orders} ({summary.refused_orders} refused)")
    print(f"fills          {summary.fills} (fill ratio {fill_ratio})")
    print(f"Queue model    {summary.queue_model}")
    print(f"Tape hash      {summary.tape_hash}")
    print(f"output hash    {summary.output_hash}")
    print(f"Gaps           {summary.gaps}")
    print(
        f"throughput     {result.records_per_second:,.0f} market records/s "
        f"({summary.tape_records:,} in {result.elapsed_seconds:.1f} s)"
    )
    print(f"results        {directory}")


if __name__ == "__main__":
    sys.exit(main())
