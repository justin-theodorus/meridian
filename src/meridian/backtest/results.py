"""A Backtest's results and the Parquet files they are kept in."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl

SUMMARY_FILE = "summary.parquet"
PNL_CURVE_FILE = "pnl_curve.parquet"
TRADES_FILE = "trades.parquet"

DECIMAL = pl.Decimal(38, 8)
TIMESTAMP = pl.Datetime("ns", "UTC")

PNL_CURVE_SCHEMA = pl.Schema({"timestamp": TIMESTAMP, "pnl": DECIMAL})
# The IDs count the records and orders of the run in one sequence. tape_offset is the last Tape
# record before or at the fill.
TRADES_SCHEMA = pl.Schema(
    {
        "fill_id": pl.String(),
        "timestamp": TIMESTAMP,
        "tape_offset": pl.UInt64(),
        "order_id": pl.UInt64(),
        "symbol": pl.String(),
        "side": pl.String(),
        "price": DECIMAL,
        "quantity": DECIMAL,
        "remaining": DECIMAL,
    }
)
_SUMMARY_SCHEMA = pl.Schema(
    {
        "strategy": pl.String(),
        "params": pl.String(),
        "symbols": pl.List(pl.String()),
        "start": TIMESTAMP,
        "end": TIMESTAMP,
        "queue_model": pl.String(),
        "tape_hash": pl.String(),
        "output_hash": pl.String(),
        "pnl": DECIMAL,
        "max_drawdown": DECIMAL,
        "sharpe": pl.Float64(),
        "turnover": DECIMAL,
        "fill_ratio": pl.Float64(),
        "orders": pl.UInt64(),
        "refused_orders": pl.UInt64(),
        "fills": pl.UInt64(),
        "tape_records": pl.UInt64(),
        "gaps": pl.UInt64(),
    }
)


@dataclass(frozen=True, slots=True)
class BacktestSummary:
    """One Backtest in one row. Money is in the symbols' Quote asset and before fees."""

    strategy: str
    params: Mapping[str, Any]
    symbols: Sequence[str]
    start_ns: int
    """Timestamp of the first and `end_ns` of the last market record replayed."""
    end_ns: int
    queue_model: str
    """"proportional" or "pessimistic"."""
    tape_hash: str
    output_hash: str
    pnl: Decimal
    max_drawdown: Decimal
    """The deepest fall between two samples of the P&L curve, as a positive amount."""
    sharpe: float | None
    """Annualized over the P&L curve's samples; None when they are too few or never vary."""
    turnover: Decimal
    """The value of all fills, buys and sells added up."""
    fill_ratio: float | None
    """The filled share of the orders' value at their limit prices; None without orders."""
    orders: int
    refused_orders: int
    """Submits refused because the symbol's book was out of sync or too old."""
    fills: int
    tape_records: int
    """Market records of the symbols in the range."""
    gaps: int


@dataclass(frozen=True, slots=True)
class BacktestResult:
    summary: BacktestSummary
    pnl_curve: pl.DataFrame
    trades: pl.DataFrame
    elapsed_seconds: float
    """Wall time of the replay. Not in the Parquet files, which are the same on every run."""

    @property
    def records_per_second(self) -> float:
        return self.summary.tape_records / self.elapsed_seconds

    def write(self, directory: Path) -> None:
        """Write the three Parquet files into a new directory.

        Raises FileExistsError rather than replace earlier results.
        """
        directory.mkdir(parents=True)
        self.pnl_curve.write_parquet(directory / PNL_CURVE_FILE)
        self.trades.write_parquet(directory / TRADES_FILE)
        # Last, so a directory with a summary is complete.
        summary_frame(self.summary).write_parquet(directory / SUMMARY_FILE)


def summary_frame(summary: BacktestSummary) -> pl.DataFrame:
    row = {
        "strategy": summary.strategy,
        "params": json.dumps(summary.params, sort_keys=True),
        "symbols": list(summary.symbols),
        "start": summary.start_ns,
        "end": summary.end_ns,
        "queue_model": summary.queue_model,
        "tape_hash": summary.tape_hash,
        "output_hash": summary.output_hash,
        "pnl": summary.pnl,
        "max_drawdown": summary.max_drawdown,
        "sharpe": summary.sharpe,
        "turnover": summary.turnover,
        "fill_ratio": summary.fill_ratio,
        "orders": summary.orders,
        "refused_orders": summary.refused_orders,
        "fills": summary.fills,
        "tape_records": summary.tape_records,
        "gaps": summary.gaps,
    }
    return pl.DataFrame([row], schema=_SUMMARY_SCHEMA)
