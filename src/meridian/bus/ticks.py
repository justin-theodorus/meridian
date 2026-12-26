"""What the `ticks` topic carries: one message per symbol and interval, keyed by the symbol.

The live Simulator publishes a tick only when something changed. Every tick states the whole top of
the book, so the latest one of a symbol is all a new reader needs. Ticks are not events of an
Account: one that is lost is not sent again, except for the top of the book it carried.
"""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from meridian.bus.events import Amount, Side


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class TickLevel(_Frozen):
    price: Amount
    quantity: Amount


class TickTrade(_Frozen):
    """A public trade at the Venue the market data comes from, not a fill of Meridian's."""

    side: Side
    """The aggressor's."""
    price: Amount
    quantity: Amount
    traded_at: datetime


class Tick(_Frozen):
    symbol: str
    published_at: datetime
    """By the Simulator's clock. The message has the same timestamp on the bus, in milliseconds."""
    bid: TickLevel | None
    ask: TickLevel | None
    """The best levels of Market liquidity. Both are None while the Simulator has no current
    book."""
    mid: Amount | None
    """None unless there are a bid and an ask."""
    trades: tuple[TickTrade, ...]
    """Every one since the last tick of the symbol, oldest first."""


def mid_of(bid: TickLevel | None, ask: TickLevel | None) -> Decimal | None:
    return None if bid is None or ask is None else (bid.price + ask.price) / 2


def encode_tick(tick: Tick) -> str:
    return tick.model_dump_json()


def decode_tick(message: bytes) -> Tick:
    """Raises `pydantic.ValidationError` for anything that is not a complete tick."""
    return Tick.model_validate_json(message)
