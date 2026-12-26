import logging
from datetime import datetime
from typing import Annotated, Self, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict, Secret, StringConstraints, model_validator

from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._outbox import record_venue_grant
from meridian.gateway._rate_limit import SubmitLimiter, SubmitLimitExceededError
from meridian.gateway._vault import CredentialVault
from meridian.gateway._venue_grants import save_grant
from meridian.gateway.binance_testnet import BinanceTestnet, Holdings, VenueUnavailableError
from meridian.gateway.database import AccountNotFoundError, GatewayDatabase
from meridian.gateway.venue import Venue, VenueCredentials

SIMULATOR_ONLY_ASSETS = ("SGD", "IDR")
"""What an Account on an external Venue never holds (ADR 0007)."""

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/accounts", tags=["accounts"])


# The API key travels in a header, so nothing else may get through.
VenueSecret = Secret[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]{1,256}$")]]


class NewVenueCredentials(BaseModel):
    """An HMAC key pair made on the Venue's testnet."""

    model_config = ConfigDict(extra="forbid")

    api_key: VenueSecret
    api_secret: VenueSecret


class NewAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    venue: Venue
    venue_credentials: NewVenueCredentials | None = None
    """Needed for an external Venue, and never returned."""

    @model_validator(mode="after")
    def _credentials_fit_the_venue(self) -> Self:
        if self.venue is Venue.SIMULATOR and self.venue_credentials is not None:
            raise ValueError("the Simulator takes no Venue credentials")
        if self.venue is not Venue.SIMULATOR and self.venue_credentials is None:
            raise ValueError("an external Venue needs Venue credentials")
        return self


class Account(BaseModel):
    id: UUID
    venue: Venue
    created_at: datetime


def _credential_vault(request: Request) -> CredentialVault:
    return cast(CredentialVault, request.app.state.credential_vault)


def _binance_testnet(request: Request) -> BinanceTestnet:
    return cast(BinanceTestnet, request.app.state.binance_testnet)


def _credential_check_limiter(request: Request) -> SubmitLimiter:
    return cast(SubmitLimiter, request.app.state.credential_check_limiter)


@router.get("")
async def list_accounts(caller: SignedInUser, database: Database) -> list[Account]:
    async with database.transaction(user_id=caller.user_id) as connection:
        cursor = connection.cursor(row_factory=class_row(Account))
        await cursor.execute(
            """
            SELECT id, venue, created_at FROM accounts
            WHERE user_id = %s ORDER BY created_at, id
            """,
            (caller.user_id,),
        )
        return await cursor.fetchall()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_account(
    body: NewAccount,
    caller: SignedInUser,
    database: Database,
    vault: Annotated[CredentialVault, Depends(_credential_vault)],
    binance_testnet: Annotated[BinanceTestnet, Depends(_binance_testnet)],
    limiter: Annotated[SubmitLimiter, Depends(_credential_check_limiter)],
) -> Account:
    """Create an Account, whose Venue never changes.

    An external Venue must accept the Venue credentials first. What the Venue account holds then
    becomes the Account's opening Venue grant.

    A Venue account that already backs an Account, or that holds SGD or IDR, answers 409. A User who
    has Venue credentials checked too often gets 429 with a Retry-After header.
    """
    account_id = uuid4()
    encrypted: bytes | None = None
    holdings: Holdings | None = None
    if body.venue_credentials is not None:
        credentials = VenueCredentials(
            api_key=body.venue_credentials.api_key.get_secret_value(),
            api_secret=body.venue_credentials.api_secret.get_secret_value(),
        )
        _count_check(limiter, caller.user_id)
        holdings = await binance_testnet.holdings(credentials)
        _require_usable(holdings)
        encrypted = vault.seal(account_id, credentials)
    return await _save_account(
        database, caller.user_id, account_id, body.venue, encrypted, holdings
    )


async def _save_account(
    database: GatewayDatabase,
    user_id: UUID,
    account_id: UUID,
    venue: Venue,
    encrypted: bytes | None,
    holdings: Holdings | None,
) -> Account:
    """Save the Account with its opening Venue grant, unless its Venue account has one already."""
    async with database.transaction(user_id=user_id, account_id=account_id) as connection:
        cursor = connection.cursor(row_factory=class_row(Account))
        await cursor.execute(
            """
            INSERT INTO accounts (
                id, user_id, venue, venue_credentials_encrypted, venue_account_id)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (venue, venue_account_id) DO NOTHING RETURNING id, venue, created_at
            """,
            (
                account_id,
                user_id,
                venue.value,
                encrypted,
                None if holdings is None else holdings.venue_account_id,
            ),
        )
        account = await cursor.fetchone()
        if account is None:
            # The same for everyone, so that it does not tell whose Account that is.
            raise HTTPException(
                status.HTTP_409_CONFLICT, "This Venue account already backs an Account"
            )
        if holdings is not None:
            grant_id = await save_grant(connection, account_id, holdings.totals)
            await record_venue_grant(connection, account_id, grant_id)
    return account


def _count_check(limiter: SubmitLimiter, user_id: UUID) -> None:
    try:
        limiter.count(user_id)
    except SubmitLimitExceededError as refusal:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many checks of Venue credentials; try again later",
            headers={"Retry-After": str(refusal.retry_after_seconds)},
        ) from None


def _require_usable(holdings: Holdings) -> None:
    """Refuse a Venue account that cannot back an Account."""
    if holdings.venue_account_id is None:
        logger.error("The Venue did not say which Venue account the credentials belong to")
        raise VenueUnavailableError("account information without the Venue account's ID")
    held = [asset for asset in SIMULATOR_ONLY_ASSETS if asset in holdings.totals]
    if held:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"The Venue account holds {' and '.join(held)}, "
            "which an Account on an external Venue cannot",
        )


@router.get("/{account_id}")
async def get_account(account_id: UUID, caller: Caller, database: Database) -> Account:
    async with database.account_transaction(caller, account_id) as connection:
        cursor = connection.cursor(row_factory=class_row(Account))
        await cursor.execute(
            "SELECT id, venue, created_at FROM accounts WHERE id = %s", (account_id,)
        )
        account = await cursor.fetchone()
    if account is None:
        raise AccountNotFoundError
    return account
