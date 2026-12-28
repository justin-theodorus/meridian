"""The parts of the gateway's messages that a Bot uses, with amounts in units of 1e-8."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict

from meridian.engine import PriceLevel, Side, TopOfBookChanged
from meridian.engine import Trade as TradeEvent

_DECIMAL_PLACES = 8
_EPOCH = datetime.fromtimestamp(0, UTC)

REJECTED = "REJECTED"
_UNDECIDED = frozenset({"PENDING_SEND", "PENDING_CANCEL"})
"""The Venue may not have answered the submit yet: an Order can be canceled before it does."""
_ENDED_EARLY = frozenset({"CANCELED", "EXPIRED", REJECTED})


def _to_units(value: object) -> int:
    units = Decimal(str(value)).scaleb(_DECIMAL_PLACES)
    if units != int(units):
        raise ValueError(f"has more than {_DECIMAL_PLACES} decimal places")
    return int(units)


def to_amount(units: int) -> str:
    whole, part = divmod(units, 10**_DECIMAL_PLACES)
    return f"{whole}.{part:0{_DECIMAL_PLACES}}"


def _to_ns(time: datetime) -> int:
    # Whole microseconds, because a float of seconds would round the nanoseconds.
    return (time - _EPOCH) // timedelta(microseconds=1) * 1000


type _Units = Annotated[int, BeforeValidator(_to_units)]


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True)


class _Level(_Message):
    price: _Units
    quantity: _Units


class _PublicTrade(_Message):
    side: Literal["BUY", "SELL"]
    price: _Units
    quantity: _Units


class TickMessage(_Message):
    """One Tick, which carries what a Backtest delivers as several trades and a top of the book."""

    symbol: str
    published_at: datetime
    bid: _Level | None
    ask: _Level | None
    trades: list[_PublicTrade]

    @property
    def published_ns(self) -> int:
        return _to_ns(self.published_at)

    def trade_events(self) -> list[TradeEvent]:
        return [
            TradeEvent(
                symbol=self.symbol,
                aggressor=Side[trade.side],
                price=trade.price,
                size=trade.quantity,
            )
            for trade in self.trades
        ]

    def top_of_book(self) -> TopOfBookChanged | None:
        """None while the Simulator has no current book."""
        if self.bid is None and self.ask is None:
            return None
        return TopOfBookChanged(
            symbol=self.symbol,
            bid=_price_level(Side.BUY, self.bid),
            ask=_price_level(Side.SELL, self.ask),
        )


def _price_level(side: Side, level: _Level | None) -> PriceLevel | None:
    return None if level is None else PriceLevel(side=side, price=level.price, size=level.quantity)


class Order(_Message):
    id: UUID
    symbol: str
    side: Literal["BUY", "SELL"]
    time_in_force: Literal["GTC", "IOC"]
    price: _Units | None
    """None for a market Order."""
    quantity: _Units
    filled_quantity: _Units
    status: str
    reason: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def created_ns(self) -> int:
        return _to_ns(self.created_at)

    @property
    def updated_ns(self) -> int:
        return _to_ns(self.updated_at)

    @property
    def is_undecided(self) -> bool:
        return self.status in _UNDECIDED

    @property
    def has_ended_early(self) -> bool:
        return self.status in _ENDED_EARLY


class Fill(_Message):
    venue_fill_id: str
    order_id: UUID
    symbol: str
    side: Literal["BUY", "SELL"]
    price: _Units
    quantity: _Units
    fee: Decimal
    fee_asset: str
    filled_at: datetime
    is_maker: bool | None = None
    """None if the Venue did not say. An older gateway leaves it out."""

    @property
    def filled_ns(self) -> int:
        return _to_ns(self.filled_at)

    @property
    def quote_fee(self) -> int:
        """The fee if it was charged in the symbol's Quote asset, else 0."""
        return _to_units(self.fee) if self.symbol.endswith(self.fee_asset) else 0


class SnapshotMessage(_Message):
    cursor: str
    orders: list[Order]
    fills: list[Fill]


class OrderMessage(_Message):
    cursor: str
    order: Order


class FillMessage(_Message):
    cursor: str
    fill: Fill


type AccountMessage = SnapshotMessage | OrderMessage | FillMessage

_ACCOUNT_MESSAGES: dict[str, type[SnapshotMessage | OrderMessage | FillMessage]] = {
    "snapshot": SnapshotMessage,
    "order": OrderMessage,
    "fill": FillMessage,
}


def decode_account_message(text: str) -> AccountMessage | None:
    """None for a message that a Bot has no use for, such as `positions`."""
    content = json.loads(text)
    model = _ACCOUNT_MESSAGES.get(content["type"])
    return None if model is None else model.model_validate(content)
