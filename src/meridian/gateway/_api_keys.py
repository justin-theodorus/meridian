from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from psycopg.rows import class_row
from pydantic import BaseModel

from meridian.gateway._credentials import API_KEY_PREFIX_LENGTH, hash_token, new_api_key
from meridian.gateway._dependencies import Database, SignedInUser

# Only a session manages keys, so a leaked key can neither mint a successor nor revoke others.
router = APIRouter(prefix="/v1/accounts/{account_id}/api-keys", tags=["API keys"])


class ApiKey(BaseModel):
    id: UUID
    prefix: str
    created_at: datetime
    revoked_at: datetime | None


class CreatedApiKey(ApiKey):
    secret: str
    """The whole key, returned here and never again."""


@router.get("")
async def list_api_keys(account_id: UUID, caller: SignedInUser, database: Database) -> list[ApiKey]:
    async with database.account_transaction(caller, account_id) as connection:
        cursor = connection.cursor(row_factory=class_row(ApiKey))
        await cursor.execute(
            """
            SELECT id, prefix, created_at, revoked_at FROM api_keys
            WHERE account_id = %s ORDER BY created_at, id
            """,
            (account_id,),
        )
        return await cursor.fetchall()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_api_key(
    account_id: UUID, caller: SignedInUser, database: Database
) -> CreatedApiKey:
    secret = new_api_key()
    async with database.account_transaction(caller, account_id) as connection:
        cursor = connection.cursor(row_factory=class_row(ApiKey))
        await cursor.execute(
            """
            INSERT INTO api_keys (account_id, key_hash, prefix) VALUES (%s, %s, %s)
            RETURNING id, prefix, created_at, revoked_at
            """,
            (account_id, hash_token(secret), secret[:API_KEY_PREFIX_LENGTH]),
        )
        key = await cursor.fetchone()
    if key is None:
        raise RuntimeError("the inserted API key was not returned")
    return CreatedApiKey(**key.model_dump(), secret=secret)


@router.delete("/{api_key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    account_id: UUID, api_key_id: UUID, caller: SignedInUser, database: Database
) -> None:
    async with database.account_transaction(caller, account_id) as connection:
        cursor = await connection.execute(
            """
            UPDATE api_keys SET revoked_at = coalesce(revoked_at, now())
            WHERE id = %s AND account_id = %s
            """,
            (api_key_id, account_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
