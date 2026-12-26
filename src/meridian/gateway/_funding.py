"""Cash movements and FX conversions, which a User records and the Ledger books (ADR 0007)."""

from typing import Annotated, Self, cast
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, model_validator

from meridian.gateway._amounts import PositiveAmount, PositiveRate
from meridian.gateway._dependencies import Database, SignedInUser
from meridian.gateway._ledger_reads import Ledger
from meridian.gateway._orders import IdempotencyKey
from meridian.gateway._rate_limit import SubmitLimiter, SubmitLimitExceededError
from meridian.gateway.database import AccountNotFoundError, GatewayDatabase, SessionPrincipal
from meridian.gateway.venue import Venue
from meridian.ledger import (
    CashMovement,
    CashMovementKind,
    FundingAsset,
    FxConversion,
    NewCashMovement,
    NewFxConversion,
)

# Every record is kept for good, and the Ledger's few connections also serve all other Accounts.
RECORDS_AT_ONCE = 60
RECORDS_WINDOW_SECONDS = 60

router = APIRouter(prefix="/v1/accounts/{account_id}", tags=["funding"])


def _limiter(request: Request) -> SubmitLimiter:
    return cast(SubmitLimiter, request.app.state.funding_limiter)


Limiter = Annotated[SubmitLimiter, Depends(_limiter)]


class CashMovementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: CashMovementKind
    asset: FundingAsset
    amount: PositiveAmount


class FxConversionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_asset: FundingAsset
    from_amount: PositiveAmount
    to_asset: FundingAsset
    rate: PositiveRate
    """How much of `to_asset` one unit of `from_asset` buys."""

    @model_validator(mode="after")
    def _changes_the_asset(self) -> Self:
        if self.from_asset == self.to_asset:
            raise ValueError("an FX conversion needs two different Assets")
        return self


@router.post("/cash-movements", status_code=status.HTTP_201_CREATED)
async def record_cash_movement(
    account_id: UUID,
    body: CashMovementRequest,
    idempotency_key: IdempotencyKey,
    caller: SignedInUser,
    database: Database,
    ledger: Ledger,
    limiter: Limiter,
) -> CashMovement:
    """Record a deposit or withdrawal, on a Simulator-routed Account only.

    A withdrawal of more than the Ledger has booked for the Account is refused with 409. After any
    refusal nothing is saved and the Idempotency key stays unused.
    """
    await _require_simulator(database, caller, account_id)
    _count(limiter, account_id)
    return await ledger.record_cash_movement(
        account_id,
        NewCashMovement(
            event_id=_event_id(account_id, idempotency_key),
            created_by=_created_by(caller),
            kind=body.kind,
            asset=body.asset,
            amount=body.amount,
        ),
    )


@router.post("/fx-conversions", status_code=status.HTTP_201_CREATED)
async def record_fx_conversion(
    account_id: UUID,
    body: FxConversionRequest,
    idempotency_key: IdempotencyKey,
    caller: SignedInUser,
    database: Database,
    ledger: Ledger,
    limiter: Limiter,
) -> FxConversion:
    """Record an exchange of one Asset for another, on a Simulator-routed Account only.

    Converting more than the Ledger has booked for the Account is refused with 409. After any
    refusal nothing is saved and the Idempotency key stays unused.
    """
    await _require_simulator(database, caller, account_id)
    _count(limiter, account_id)
    return await ledger.record_fx_conversion(
        account_id,
        NewFxConversion(
            event_id=_event_id(account_id, idempotency_key),
            created_by=_created_by(caller),
            from_asset=body.from_asset,
            from_amount=body.from_amount,
            to_asset=body.to_asset,
            rate=body.rate,
        ),
    )


async def _require_simulator(
    database: GatewayDatabase, caller: SessionPrincipal, account_id: UUID
) -> None:
    async with database.account_transaction(caller, account_id) as connection:
        cursor = await connection.execute("SELECT venue FROM accounts WHERE id = %s", (account_id,))
        account = await cursor.fetchone()
    if account is None:
        raise AccountNotFoundError
    if Venue(account["venue"]) is not Venue.SIMULATOR:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Only a Simulator-routed Account takes Cash movements and FX conversions",
        )


def _count(limiter: SubmitLimiter, account_id: UUID) -> None:
    try:
        limiter.count(account_id)
    except SubmitLimitExceededError as refusal:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many Cash movements and FX conversions on this Account; try again later",
            headers={"Retry-After": str(refusal.retry_after_seconds)},
        ) from None


def _event_id(account_id: UUID, idempotency_key: str) -> UUID:
    return uuid5(account_id, idempotency_key)


def _created_by(caller: SessionPrincipal) -> str:
    return f"user:{caller.user_id}"
