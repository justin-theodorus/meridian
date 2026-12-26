"""Where the gateway gets the Mid that open positions are marked to."""

from datetime import date
from decimal import Decimal
from typing import Protocol

from meridian.gateway.venue import Symbol


class MarkSource(Protocol):
    def mid(self, symbol: Symbol) -> Decimal | None:
        """The latest Mid, or None while there is none. It must not block."""

    def opening_mid(self, symbol: Symbol, trading_day: date) -> Decimal | None:
        """The Mid at 00:00 Singapore time, when the Trading day began, or None if it is not known.

        `trading_day` is the current one.
        """


class NoMarks:
    """For a gateway without a bus to get ticks from. Each Account's positions are marked to its
    own last fill price instead, and measured from Average cost."""

    def mid(self, symbol: Symbol) -> Decimal | None:
        return None

    def opening_mid(self, symbol: Symbol, trading_day: date) -> Decimal | None:
        return None
