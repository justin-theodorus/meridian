"""A Backtest's results and the Parquet files they are kept in."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import polars as pl

SUMMARY_FILE = "summary.parquet"
PNL_CURVE_FILE = "pnl_curve.parquet"
TRADES_FILE = "trades.parquet"

DECIMAL = pl.Decimal(38, 8)
TIMESTAMP = pl.Datetime("ns", "UTC")

PNL_CURVE_SCHEMA = pl.Schema({"timestamp": TIMESTAMP, "pnl": DECIMAL})
# The fill IDs count the records and orders of the run in one sequence, and so do the order IDs of a
# run without latency. With latency the orders are numbered on their own, from 1. tape_offset is the
# last Tape record before or at the fill, and fee is in the symbol's Quote asset.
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
        "fee": DECIMAL,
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
        "maker_fee_rate": DECIMAL,
        "taker_fee_rate": DECIMAL,
        "latency_ns": pl.UInt64(),
        "tape_hash": pl.String(),
        "output_hash": pl.String(),
        "pnl": DECIMAL,
        "max_drawdown": DECIMAL,
        "sharpe": pl.Float64(),
        "turnover": DECIMAL,
        "fees": DECIMAL,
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
    """One Backtest in one row. Money is in the symbols' Quote asset."""

    strategy: str
    params: Mapping[str, Any]
    symbols: Sequence[str]
    start_ns: int
    """Timestamp of the first and `end_ns` of the last market record replayed."""
    end_ns: int
    queue_model: str
    """"proportional" or "pessimistic"."""
    maker_fee_rate: Decimal
    """The fee of a resting order's fill as a share of its value, so 0.001 is 0.1 percent."""
    taker_fee_rate: Decimal
    """The same for an order that filled on arrival."""
    latency_ns: int
    """Event time from a submit until the order reached the engine."""
    tape_hash: str
    output_hash: str
    pnl: Decimal
    """After fees."""
    max_drawdown: Decimal
    """The deepest fall between two samples of the P&L curve, as a positive amount."""
    sharpe: float | None
    """Annualized over the P&L curve's samples; None when they are too few or never vary."""
    turnover: Decimal
    """The value of all fills, buys and sells added up, without fees."""
    fees: Decimal
    fill_ratio: float | None
    """The filled share of the orders' value at their limit prices; None without orders."""
    orders: int
    """Those the engine took. One still on its way when the range ended is not counted."""
    refused_orders: int
    """Refused because the symbol's book was out of sync or too old, at the submit or on arrival."""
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

    def with_given_params(self, params: Mapping[str, Any]) -> Self:
        """Fill in the parameters of a strategy that is no dataclass, which it does not tell."""
        if self.summary.params:
            return self
        return replace(self, summary=replace(self.summary, params=dict(params)))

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
        "maker_fee_rate": summary.maker_fee_rate,
        "taker_fee_rate": summary.taker_fee_rate,
        "latency_ns": summary.latency_ns,
        "tape_hash": summary.tape_hash,
        "output_hash": summary.output_hash,
        "pnl": summary.pnl,
        "max_drawdown": summary.max_drawdown,
        "sharpe": summary.sharpe,
        "turnover": summary.turnover,
        "fees": summary.fees,
        "fill_ratio": summary.fill_ratio,
        "orders": summary.orders,
        "refused_orders": summary.refused_orders,
        "fills": summary.fills,
        "tape_records": summary.tape_records,
        "gaps": summary.gaps,
    }
    return pl.DataFrame([row], schema=_SUMMARY_SCHEMA)
