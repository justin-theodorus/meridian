"""Run a Backtest: `python -m meridian.backtest <tape> --symbol BTCUSDT --out <directory>`."""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from meridian.backtest._pnl import UNITS_PER_ONE
from meridian.backtest.loading import REFERENCE_STRATEGY, load_strategy
from meridian.backtest.results import BacktestResult
from meridian.backtest.runner import EmptyTapeRangeError, TapePosition, run_backtest
from meridian.engine import FeeRates, QueueModel
from meridian.tape import TapeCorruptError


def main(arguments: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    if options.out.exists():
        # Checked before the replay, which can take minutes.
        print(f"{options.out} already exists", file=sys.stderr)
        return 1
    try:
        strategy = load_strategy(options.strategy, options.params)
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
            fee_rates=FeeRates(maker=options.maker_fee, taker=options.taker_fee),
            latency_ns=options.latency_ms,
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
    fee = "as a share of its value, such as 0.001 for 0.1 percent, default: 0"
    parser.add_argument(
        "--maker-fee", type=_fee_rate, default=0, help=f"fee of a resting order's fill, {fee}"
    )
    parser.add_argument(
        "--taker-fee", type=_fee_rate, default=0, help=f"fee of a fill on arrival, {fee}"
    )
    parser.add_argument(
        "--latency-ms",
        type=_milliseconds,
        default=0,
        help="event time an order needs to reach the engine, default: 0",
    )
    return parser


def _tape_position(text: str) -> TapePosition:
    if text.isdecimal():
        return int(text)
    position = datetime.fromisoformat(text)
    if position.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{text} needs a UTC offset, such as {text}Z")
    return position


def _fee_rate(text: str) -> int:
    """The rate in units of 1e-8."""
    return _whole_units(text, 8, "a rate from 0 to 1 with up to 8 decimals", largest=UNITS_PER_ONE)


def _milliseconds(text: str) -> int:
    """The duration in nanoseconds, at most a day."""
    largest = 24 * 60 * 60 * 10**9
    return _whole_units(text, 6, "milliseconds from 0 to a day", largest=largest)


def _whole_units(text: str, decimal_places: int, expected: str, *, largest: int) -> int:
    try:
        units = Decimal(text).scaleb(decimal_places)
    except ArithmeticError:
        units = Decimal(-1)
    if not units.is_finite() or units != units.to_integral_value() or not 0 <= units <= largest:
        raise argparse.ArgumentTypeError(f"{text} is not {expected}")
    return int(units)


def _print_report(result: BacktestResult, directory: Path) -> None:
    summary = result.summary
    print(f"strategy       {summary.strategy} on {', '.join(summary.symbols)}")
    print(f"P&L            {summary.pnl} (max drawdown {summary.max_drawdown})")
    print(
        f"fees           {summary.fees} "
        f"(maker {summary.maker_fee_rate:%}, taker {summary.taker_fee_rate:%})"
    )
    print(f"Sharpe         {'n/a' if summary.sharpe is None else f'{summary.sharpe:.2f}'}")
    print(f"turnover       {summary.turnover}")
    fill_ratio = "n/a" if summary.fill_ratio is None else f"{summary.fill_ratio:.1%}"
    print(f"orders         {summary.orders} ({summary.refused_orders} refused)")
    print(f"fills          {summary.fills} (fill ratio {fill_ratio})")
    print(f"Queue model    {summary.queue_model}")
    print(f"latency        {summary.latency_ns / 10**6:g} ms")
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
