"""Where the gateway gets the Mid that open positions are marked to."""

from decimal import Decimal
from typing import Protocol

from meridian.gateway.venue import Symbol


class MarkSource(Protocol):
    def mid(self, symbol: Symbol) -> Decimal | None:
        """The latest Mid, or None while there is none. It must not block."""


class NoMarks:
    """Stands in until the gateway receives ticks (#33): it never has a Mid, so each Account's
    positions are marked to its own last fill price."""

    def mid(self, symbol: Symbol) -> Decimal | None:
        return None
