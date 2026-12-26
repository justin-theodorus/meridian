"""Backtests: a strategy run over a Tape range in lockstep with the Simulator's engine."""

from meridian.backtest.reference import JoinBestPrices
from meridian.backtest.results import BacktestResult, BacktestSummary
from meridian.backtest.runner import EmptyTapeRangeError, TapePosition, run_backtest
from meridian.backtest.strategy import Strategy, Subscription, Tick, Trading
from meridian.backtest.sweep import InvalidSweepError, run_sweep

__all__ = [
    "BacktestResult",
    "BacktestSummary",
    "EmptyTapeRangeError",
    "InvalidSweepError",
    "JoinBestPrices",
    "Strategy",
    "Subscription",
    "TapePosition",
    "Tick",
    "Trading",
    "run_backtest",
    "run_sweep",
]
