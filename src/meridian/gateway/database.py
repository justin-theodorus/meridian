"""Gateway database access, with row-level security scoped on every transaction (ADR 0010)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

type Connection = AsyncConnection[DictRow]


@dataclass(frozen=True, slots=True)
class SessionPrincipal:
    """A signed-in User, who may address any Account they own."""

    user_id: UUID


@dataclass(frozen=True, slots=True)
class ApiKeyPrincipal:
    """A Bot, which may address only the Account its API key belongs to."""

    account_id: UUID


type Principal = SessionPrincipal | ApiKeyPrincipal


class AccountNotFoundError(Exception):
    """The Account does not exist or the caller may not address it; callers cannot tell which."""


class GatewayDatabase:
    def __init__(self, url: str) -> None:
        self._pool: AsyncConnectionPool[Connection] = AsyncConnectionPool(
            url,
            connection_class=AsyncConnection[DictRow],
            kwargs={"row_factory": dict_row},
            open=False,
        )

    async def open(self) -> None:
        await self._pool.open(wait=True)
        try:
            await self._refuse_role_that_escapes_isolation()
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        await self._pool.close()

    async def _refuse_role_that_escapes_isolation(self) -> None:
        async with self.transaction() as connection:
            cursor = await connection.execute(
                """
                SELECT 1 FROM pg_roles r
                WHERE r.rolname = current_user AND (
                    r.rolsuper OR r.rolbypassrls OR EXISTS (
                        SELECT FROM pg_class c
                        WHERE c.relnamespace = 'public'::regnamespace
                          AND c.relkind IN ('r', 'p')
                          AND pg_has_role(r.oid, c.relowner, 'USAGE')))
                """
            )
            if await cursor.fetchone() is not None:
                raise RuntimeError(
                    "the gateway's database role bypasses row-level security; use gateway_app"
                )

    @asynccontextmanager
    async def transaction(
        self,
        *,
        user_id: UUID | None = None,
        account_id: UUID | None = None,
        api_key_hash: bytes | None = None,
    ) -> AsyncIterator[Connection]:
        """Run one transaction that sees only the rows its scope allows.

        With no scope it sees no Account-scoped rows at all.
        """
        async with self._pool.connection() as connection:
            await _set_scope(
                connection, user_id=user_id, account_id=account_id, api_key_hash=api_key_hash
            )
            yield connection

    @asynccontextmanager
    async def account_transaction(
        self, principal: Principal, account_id: UUID
    ) -> AsyncIterator[Connection]:
        """Run one transaction scoped to a single Account the caller may address."""
        match principal:
            case ApiKeyPrincipal():
                if principal.account_id != account_id:
                    raise AccountNotFoundError
                async with self.transaction(account_id=account_id) as connection:
                    yield connection
            case SessionPrincipal(user_id=user_id):
                async with self.transaction(user_id=user_id) as connection:
                    owned = await connection.execute(
                        "SELECT 1 FROM accounts WHERE id = %s AND user_id = %s",
                        (account_id, user_id),
                    )
                    if await owned.fetchone() is None:
                        raise AccountNotFoundError
                    await _set_scope(connection, account_id=account_id)
                    yield connection


async def _set_scope(
    connection: Connection,
    *,
    user_id: UUID | None = None,
    account_id: UUID | None = None,
    api_key_hash: bytes | None = None,
) -> None:
    """Replace the whole scope of the current transaction; it ends with the transaction."""
    await connection.execute(
        """
        SELECT set_config('meridian.user_id', %s, true),
               set_config('meridian.account_id', %s, true),
               set_config('meridian.api_key_hash', %s, true)
        """,
        (
            str(user_id) if user_id else "",
            str(account_id) if account_id else "",
            api_key_hash.hex() if api_key_hash else "",
        ),
    )
