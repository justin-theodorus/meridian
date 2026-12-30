"""The Venue interface: how the gateway places Orders without knowing which Venue it talks to.

The Simulator, the Binance testnet and the tests' fake Venue each implement `VenueAdapter`.
"""

from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from meridian.ledger import VenueRecords


class Venue(StrEnum):
    SIMULATOR = "simulator"
    BINANCE_TESTNET = "binance_testnet"


@dataclass(frozen=True, slots=True)
class VenueCredentials:
    """What signs in to an Account's Venue account. Never log or return them."""

    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


class Symbol(StrEnum):
    BTCUSDT = "BTCUSDT"
    ETHUSDT = "ETHUSDT"


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"


class TimeInForce(StrEnum):
    GTC = "GTC"
    IOC = "IOC"


@dataclass(frozen=True, slots=True)
class VenueOrderRef:
    """Names an Order at its Venue. The Account selects the Venue account it was placed with."""

    account_id: UUID
    venue_client_order_id: str


@dataclass(frozen=True, slots=True)
class VenueOrder:
    ref: VenueOrderRef
    symbol: Symbol
    side: Side
    type: OrderType
    time_in_force: TimeInForce
    price: Decimal | None
    """None for a market Order."""
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class AcceptanceReported:
    """The Venue holds the Order. Only needed for a submit whose acknowledgement was lost."""

    ref: VenueOrderRef


@dataclass(frozen=True, slots=True)
class FillReported:
    ref: VenueOrderRef
    venue_fill_id: str
    """Unique across the whole Venue. An adapter whose Venue numbers fills per symbol, or gives
    both sides of a match one number, adds what is missing."""
    price: Decimal
    quantity: Decimal
    fee: Decimal
    fee_asset: str
    filled_at: datetime
    is_maker: bool | None = None
    """Whether the Order rested before this fill, or None if the Venue does not say."""


@dataclass(frozen=True, slots=True)
class CancelReported:
    ref: VenueOrderRef
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ExpiryReported:
    """An IOC Order's unfilled remainder expired."""

    ref: VenueOrderRef


@dataclass(frozen=True, slots=True)
class ResetReported:
    """A Venue reset: the Venue wiped the Account and gave it a new Venue grant.

    It is recorded only if nothing moved on while the Venue was asked, that is, if `previous_grant`
    is still the latest, `fill_count` fills are still all there are, and every open Order is in
    `lost` or `kept`. Otherwise `balances` could hold a fill that is yet to be recorded, or lack one
    that already is. The adapter then reports it again.
    """

    account_id: UUID
    balances: Mapping[str, Decimal]
    """What the Account holds now, which includes any fills since the reset."""
    lost: frozenset[VenueOrderRef]
    """The open Orders that were wiped, or whose submit never arrived."""
    kept: frozenset[VenueOrderRef]
    """The other open Orders: placed since the reset, or still on their way."""
    previous_grant: UUID
    fill_count: int


type VenueUpdate = (
    AcceptanceReported | FillReported | CancelReported | ExpiryReported | ResetReported
)


class VenueRejectedError(Exception):
    """The Venue definitely refused the Order, so it will never fill."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UnknownOrderError(Exception):
    """The Venue has no such open Order: it ended, or its submit has not arrived."""


class VenueResetPendingError(Exception):
    """A Venue reset may have happened that is not booked everywhere yet, so asking again helps.

    Reconciliation never compares across one (ADR 0007).
    """


class VenueRecordKeeper(Protocol):
    """An external Venue, whose own records Reconciliation compares the Ledger with."""

    async def records(self, account_id: UUID) -> VenueRecords:
        """The Account's balances and fills. Raises what `check_for_reset` does."""

    async def check_for_reset(self, account_id: UUID) -> None:
        """Raise `VenueResetPendingError` if the Venue seems to have been reset since the latest
        Venue grant."""


class VenueAdapter(Protocol):
    async def submit(self, order: VenueOrder) -> None:
        """Place the Order, returning once the Venue has acknowledged it.

        Raises `VenueRejectedError` for a refusal. Any other exception means the outcome is
        unknown: the Venue may hold the Order. That includes a refusal because the Venue client
        order ID is already in use, which means an earlier submit of this same Order got through.
        """

    async def has_order(self, order: VenueOrder) -> bool:
        """Look the Order up by its Venue client order ID, whatever has become of it since.

        False leads to a resend, so return it only when the Venue confirms it has no such Order and
        no earlier submit of it can still arrive. Raise when that is not certain.
        """

    async def cancel(self, ref: VenueOrderRef, symbol: Symbol) -> None:
        """Ask the Venue to cancel. Safe to repeat, and only a request: `updates` reports the end,
        in order with any fill that beat it.

        Raises `UnknownOrderError` if the Venue says that it has no such open Order. An adapter
        whose Venue also takes the cancel of an Order that ended need not raise it for that.
        """

    def updates(self) -> AsyncGenerator[VenueUpdate]:
        """Stream what happens to every Account's Orders, in the order it happened at the Venue.

        This includes what happened while no gateway was listening, such as a fill during a restart.
        An update may be delivered again. Asking for the next one means the last one is dealt with.
        """

    def waiting_since(self) -> float | None:
        """Since when, by `time.monotonic`, the oldest update that `updates` has not been asked past
        may have been waiting. None if there is none, also while the Venue is away."""
