from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Self, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request, status
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Secret, StringConstraints, model_validator

from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._outbox import record_venue_grant
from meridian.gateway._vault import CredentialVault
from meridian.gateway.binance_testnet import BinanceTestnet
from meridian.gateway.database import AccountNotFoundError, Connection
from meridian.gateway.venue import Venue, VenueCredentials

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
) -> Account:
    """Create an Account, whose Venue never changes.

    An external Venue must accept the Venue credentials first. What the Venue account holds then
    becomes the Account's opening Venue grant.
    """
    account_id = uuid4()
    encrypted: bytes | None = None
    opening_balances: dict[str, Decimal] | None = None
    if body.venue_credentials is not None:
        credentials = VenueCredentials(
            api_key=body.venue_credentials.api_key.get_secret_value(),
            api_secret=body.venue_credentials.api_secret.get_secret_value(),
        )
        opening_balances = await binance_testnet.balances(credentials)
        encrypted = vault.seal(account_id, credentials)
    async with database.transaction(user_id=caller.user_id, account_id=account_id) as connection:
        cursor = connection.cursor(row_factory=class_row(Account))
        await cursor.execute(
            """
            INSERT INTO accounts (id, user_id, venue, venue_credentials_encrypted)
            VALUES (%s, %s, %s, %s) RETURNING id, venue, created_at
            """,
            (account_id, caller.user_id, body.venue.value, encrypted),
        )
        account = await cursor.fetchone()
        if opening_balances is not None:
            await _record_grant(connection, account_id, opening_balances)
    if account is None:
        raise RuntimeError("the inserted Account was not returned")
    return account


async def _record_grant(
    connection: Connection, account_id: UUID, balances: Mapping[str, Decimal]
) -> None:
    grant_id = uuid4()
    amounts = {asset: format(total, "f") for asset, total in balances.items()}
    await connection.execute(
        "INSERT INTO venue_grants (id, account_id, balances) VALUES (%s, %s, %s)",
        (grant_id, account_id, Jsonb(amounts)),
    )
    await record_venue_grant(connection, account_id, grant_id)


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
