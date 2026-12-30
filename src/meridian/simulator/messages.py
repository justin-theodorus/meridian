"""The live Simulator's HTTP messages, shared by the service and the gateway's adapter.

Decimals travel as strings, so no value passes through a binary float.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, PlainSerializer

from meridian.marketdata import Side

ORDER_NOT_FOUND = "Order not found"
"""The detail of the 404 for a cancel, which tells it from the 404 of anything else."""

Amount = Annotated[Decimal, PlainSerializer(lambda value: format(value, "f"), return_type=str)]


class OrderState(StrEnum):
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"


class SubmitRequest(BaseModel):
    symbol: str
    side: Side
    type: str
    time_in_force: str
    price: Amount | None
    quantity: Amount
    lookup_id: str | None = None
    """What the last lookup of this order answered, if there was one. See `OrderNotFound`."""


class OrderView(BaseModel):
    symbol: str
    side: Side
    price: Amount | None
    quantity: Amount
    filled_quantity: Amount
    state: OrderState


class OrderNotFound(BaseModel):
    """The Simulator has no such order, and from now on takes one only with this `lookup_id`.

    A submit sent before the lookup cannot carry it, so it is refused however late it arrives.
    """

    lookup_id: str


class Rejection(BaseModel):
    """The order was refused for good and will never fill."""

    reason: str


class FillUpdate(BaseModel):
    kind: Literal["fill"] = "fill"
    account_id: UUID
    venue_client_order_id: str
    fill_id: str
    price: Amount
    quantity: Amount
    fee: Amount
    fee_asset: str
    filled_at: datetime


class CancelUpdate(BaseModel):
    kind: Literal["cancel"] = "cancel"
    account_id: UUID
    venue_client_order_id: str


class ExpireUpdate(BaseModel):
    """What an IOC order could not fill on arrival ended."""

    kind: Literal["expire"] = "expire"
    account_id: UUID
    venue_client_order_id: str


type OrderUpdate = FillUpdate | CancelUpdate | ExpireUpdate


class UpdateBatch(BaseModel):
    updates: list[Annotated[OrderUpdate, Field(discriminator="kind")]]
    cursor: int | None
    """Asking for the updates after it says that these are dealt with. None if there never were
    any."""
    tape_id: int | None = None
    """Tells this Tape from others, whose offsets mean something else. None while it is empty."""


class SymbolProgress(BaseModel):
    """How far one symbol's engine got through the Tape."""

    matched_to: int
    """Every record of the symbol below this Tape offset is matched."""
    output_hash: str
    """Hash of every event of the symbol up to there. A replay of the Tape to the same offset
    repeats it."""


class Progress(BaseModel):
    """How far the engines got through the Tape. Caught up once `matched_to` equals `tape_end`."""

    tape_end: int
    """The Tape offset the next record gets."""
    matched_to: int
    """Every record below this Tape offset is matched, whatever its symbol."""
    symbols: dict[str, SymbolProgress]
    """Each symbol the Tape has a record of. There is no hash over all of them, because their
    engines do not emit in one order."""


class Balances(BaseModel):
    """What an Account's fills added to and took from each Asset, so it can be below zero.

    The Simulator does not know what the Account was funded with.
    """

    balances: dict[str, Amount]
