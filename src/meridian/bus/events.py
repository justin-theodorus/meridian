"""What each topic carries, as JSON. Every message is keyed by the event's Account ID.

An event may be delivered more than once, always with the same `event_id`. The first deliveries of
one Account's events on one topic arrive in the order the changes were committed; there is no order
between topics. Adding a field is safe, because consumers ignore fields they do not know.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, TypeAdapter

# Exact and never in exponent form, unlike str(Decimal).
Amount = Annotated[Decimal, PlainSerializer(lambda value: format(value, "f"), return_type=str)]
Symbol = Literal["BTCUSDT", "ETHUSDT"]
Side = Literal["BUY", "SELL"]


class Topic(StrEnum):
    ORDERS = "orders"
    FILLS = "fills"


class _Event(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: UUID
    account_id: UUID


class OrderEvent(_Event):
    """An Order as it stands after a change, starting with the submit that created it."""

    event_type: Literal["order_changed"] = "order_changed"
    order_id: UUID
    symbol: Symbol
    side: Side
    type: Literal["LIMIT", "MARKET"]
    time_in_force: Literal["GTC", "IOC"]
    price: Amount | None
    quantity: Amount
    filled_quantity: Amount
    status: Literal[
        "PENDING_SEND",
        "ACCEPTED",
        "PARTIALLY_FILLED",
        "PENDING_CANCEL",
        "FILLED",
        "CANCELED",
        "EXPIRED",
        "REJECTED",
    ]
    reason: str | None
    acknowledged_at: datetime | None
    """When the outcome of the send became known; None while the Venue may or may not hold it."""
    created_at: datetime
    updated_at: datetime


class FillEvent(_Event):
    """A fill the Venue reported. Fills never change."""

    event_type: Literal["fill_recorded"] = "fill_recorded"
    order_id: UUID
    symbol: Symbol
    side: Side
    venue: str
    venue_fill_id: str
    """Unique per Venue; what Reconciliation matches fills by."""
    price: Amount
    quantity: Amount
    fee: Amount
    fee_asset: str
    filled_at: datetime


type BusEvent = OrderEvent | FillEvent

_ANY_EVENT: TypeAdapter[BusEvent] = TypeAdapter(
    Annotated[OrderEvent | FillEvent, Field(discriminator="event_type")]
)


def encode_event(event: BusEvent) -> str:
    return event.model_dump_json()


def decode_event(message: bytes) -> BusEvent:
    """Raises `pydantic.ValidationError` for anything that is not a known, complete event."""
    return _ANY_EVENT.validate_json(message)
