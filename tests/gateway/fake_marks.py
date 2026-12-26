from decimal import Decimal

from meridian.gateway.venue import Symbol


class FakeMarks:
    """A mark source whose Mids the test sets."""

    def __init__(self) -> None:
        self._mids: dict[Symbol, Decimal] = {}

    def set(self, symbol: str, mid: str) -> None:
        self._mids = {**self._mids, Symbol(symbol): Decimal(mid)}

    def mid(self, symbol: Symbol) -> Decimal | None:
        return self._mids.get(symbol)
