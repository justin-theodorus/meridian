"""The Simulator realism report: a Bot's testnet fills against those of a Backtest (ADR 0017)."""

from meridian.realism._comparison import (
    ComparedOrder,
    Comparison,
    NothingToCompareError,
    Position,
    Verdict,
    compare_run,
)
from meridian.realism._live_run import Fill, LiveOrder, LiveRun, live_run
from meridian.realism._report import REPORT_FILE, orders_frame, render_report, write_report

__all__ = [
    "REPORT_FILE",
    "ComparedOrder",
    "Comparison",
    "Fill",
    "LiveOrder",
    "LiveRun",
    "NothingToCompareError",
    "Position",
    "Verdict",
    "compare_run",
    "live_run",
    "orders_frame",
    "render_report",
    "write_report",
]
