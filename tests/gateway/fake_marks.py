from datetime import date
from decimal import Decimal

from meridian.gateway.venue import Symbol


class FakeMarks:
    """A mark source whose Mids the test sets."""

    def __init__(self) -> None:
        self._mids: dict[Symbol, Decimal] = {}
        self._opening_mids: dict[Symbol, Decimal] = {}

    def set(self, symbol: str, mid: str) -> None:
        self._mids = {**self._mids, Symbol(symbol): Decimal(mid)}

    def set_opening(self, symbol: str, mid: str) -> None:
        """Set the Mid that every Trading day began with."""
        self._opening_mids = {**self._opening_mids, Symbol(symbol): Decimal(mid)}

    def mid(self, symbol: Symbol) -> Decimal | None:
        return self._mids.get(symbol)

    def opening_mid(self, symbol: Symbol, trading_day: date) -> Decimal | None:
        return self._opening_mids.get(symbol)
