from datetime import datetime
from enum import StrEnum
from uuid import UUID

from fastapi import APIRouter, status
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway.database import AccountNotFoundError

router = APIRouter(prefix="/v1/accounts", tags=["accounts"])


class Venue(StrEnum):
    SIMULATOR = "simulator"


class NewAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    venue: Venue


class Account(BaseModel):
    id: UUID
    venue: Venue
    created_at: datetime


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
async def create_account(body: NewAccount, caller: SignedInUser, database: Database) -> Account:
    async with database.transaction(user_id=caller.user_id) as connection:
        cursor = connection.cursor(row_factory=class_row(Account))
        await cursor.execute(
            "INSERT INTO accounts (user_id, venue) VALUES (%s, %s) RETURNING id, venue, created_at",
            (caller.user_id, body.venue.value),
        )
        account = await cursor.fetchone()
    if account is None:
        raise RuntimeError("the inserted Account was not returned")
    return account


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
