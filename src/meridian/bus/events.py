"""What the topics of Account events carry, as JSON, keyed by the event's Account ID.

The `ticks` topic is different; see `meridian.bus.ticks`.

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

# Exact and never in exponent form, unlike str(Decimal). The limits are far beyond any real amount
# and keep the Ledger's arithmetic, which has 200 digits, exact.
Amount = Annotated[
    Decimal,
    Field(max_digits=64, decimal_places=32),
    PlainSerializer(lambda value: format(value, "f"), return_type=str),
]
# Short enough for a Postgres index, and without the one character that its text cannot hold.
Name = Annotated[str, Field(max_length=200, pattern=r"^[^\x00]*$")]
Symbol = Literal["BTCUSDT", "ETHUSDT"]
Side = Literal["BUY", "SELL"]


class Topic(StrEnum):
    ORDERS = "orders"
    FILLS = "fills"
    """All a Venue does to an Account's balances, in one order: fills, Venue grants and resets."""
    TICKS = "ticks"
    """The market, keyed by symbol."""
    DEAD_LETTERS = "dead-letters"
    """What a consumer could never apply; see `meridian.bus.dead_letters`."""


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
    venue: Name
    venue_fill_id: Name
    """Unique per Venue; what Reconciliation matches fills by."""
    price: Amount
    quantity: Amount
    fee: Amount
    fee_asset: Name
    filled_at: datetime
    is_maker: bool | None = None
    """Whether the Order rested before this fill. None if the Venue did not say, and absent from
    events published before the gateway kept it."""


class VenueGrantEvent(_Event):
    """What an external Venue gave the Account, its only source of funds (ADR 0007)."""

    event_type: Literal["venue_granted"] = "venue_granted"
    venue: Name
    balances: dict[Name, Amount]
    """Amount per Asset, without Assets the Account holds nothing of."""
    granted_at: datetime


class VenueResetEvent(_Event):
    """An external Venue wiped the Account and gave it a new Venue grant (ADR 0007).

    Fills published before it are part of what was wiped, or are already in `balances`. Fills
    published after it are in neither.
    """

    event_type: Literal["venue_reset"] = "venue_reset"
    venue: Name
    balances: dict[Name, Amount]
    """The new grant: amount per Asset, without Assets the Account holds nothing of."""
    granted_at: datetime
    """When the reset was detected. The Venue does not say when it happened."""


type BusEvent = OrderEvent | FillEvent | VenueGrantEvent | VenueResetEvent

_ANY_EVENT: TypeAdapter[BusEvent] = TypeAdapter(
    Annotated[
        OrderEvent | FillEvent | VenueGrantEvent | VenueResetEvent,
        Field(discriminator="event_type"),
    ]
)


def encode_event(event: BusEvent) -> str:
    return event.model_dump_json()


def decode_event(message: bytes) -> BusEvent:
    """Raises `pydantic.ValidationError` for anything that is not a known, complete event."""
    return _ANY_EVENT.validate_json(message)
