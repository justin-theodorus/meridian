"""A Backtest's money, kept in exact integers.

Prices and quantities are in units of 1e-8, so their products are in units of 1e-16.
"""

import math
from collections.abc import Sequence
from itertools import pairwise
from statistics import fmean, stdev

from meridian.engine import OrderFilled, Side, TopOfBookChanged

UNITS_PER_ONE = 10**8
_NS_PER_YEAR = 365 * 24 * 60 * 60 * 10**9


class PnlTracker:
    """Cash, positions and order totals over every symbol, which must share one Quote asset."""

    def __init__(self) -> None:
        self._cash = 0
        self._positions: dict[str, int] = {}
        # Twice the price to mark at, because a Mid can fall between two units.
        self._double_marks: dict[str, int] = {}
        self._limits: dict[int, int] = {}
        self._traded = 0
        self._fees = 0
        self._ordered_at_limit = 0
        self._filled_at_limit = 0
        self.order_count = 0

    def on_accepted(self, order_id: int, *, price: int, quantity: int) -> None:
        self.order_count += 1
        self._limits[order_id] = price
        self._ordered_at_limit += price * quantity

    def on_fill(self, fill: OrderFilled) -> None:
        signed = fill.quantity if fill.side is Side.BUY else -fill.quantity
        self._cash -= signed * fill.price + fill.fee * UNITS_PER_ONE
        self._fees += fill.fee
        self._positions[fill.symbol] = self._positions.get(fill.symbol, 0) + signed
        # Only until the book first has a Mid.
        self._double_marks.setdefault(fill.symbol, 2 * fill.price)
        self._traded += fill.quantity * fill.price
        self._filled_at_limit += fill.quantity * self._limits[fill.order_id]
        if fill.remaining == 0:
            del self._limits[fill.order_id]

    def mark(self, top: TopOfBookChanged) -> None:
        """Mark a symbol to its Mid. A book with an empty side has none and keeps the last mark."""
        if top.bid is not None and top.ask is not None:
            self._double_marks[top.symbol] = top.bid.price + top.ask.price

    def pnl(self) -> int:
        """Realized plus unrealized P&L after fees, in units of 1e-8 of the Quote asset."""
        double_value = sum(
            quantity * self._double_marks[symbol] for symbol, quantity in self._positions.items()
        )
        return _rounded(2 * self._cash + double_value, 2 * UNITS_PER_ONE)

    def fees(self) -> int:
        """The fees of all fills in units of 1e-8 of the Quote asset."""
        return self._fees

    def turnover(self) -> int:
        """The value of all fills in units of 1e-8 of the Quote asset."""
        return _rounded(self._traded, UNITS_PER_ONE)

    def fill_ratio(self) -> float | None:
        """The filled share of all accepted orders, weighted by their value at the limit price."""
        if self._ordered_at_limit == 0:
            return None
        return self._filled_at_limit / self._ordered_at_limit


def max_drawdown(pnl: Sequence[int]) -> int:
    """The deepest fall below an earlier sample, as a positive number."""
    deepest = 0
    peak = pnl[0]
    for value in pnl:
        peak = max(peak, value)
        deepest = max(deepest, peak - value)
    return deepest


def sharpe(pnl: Sequence[int], interval_ns: int) -> float | None:
    """Annualized Sharpe ratio of the P&L changes between evenly spaced samples.

    The risk-free rate is zero and a year has 365 days, as crypto trades every day. None when
    there are fewer than two changes or they never vary.
    """
    changes = [after - before for before, after in pairwise(pnl)]
    if len(changes) < 2:
        return None
    deviation = stdev(changes)
    if deviation == 0:
        return None
    return fmean(changes) / deviation * math.sqrt(_NS_PER_YEAR / interval_ns)


def _rounded(value: int, divisor: int) -> int:
    return (value + divisor // 2) // divisor
