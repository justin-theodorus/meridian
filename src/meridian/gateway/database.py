"""Gateway database access, with row-level security scoped on every transaction (ADR 0010)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from meridian.gateway._account_changes import AccountChanges
from meridian.postgres import ROLE_ESCAPES_ISOLATION

# psycopg's own default for the pool, of which streams may use half.
_CONNECTIONS = 4
_STREAM_CONNECTIONS = 2


class Connection(AsyncConnection[DictRow]):
    changed_account_id: UUID | None = None
    """The Account that the current transaction has recorded events for, if any."""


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
            connection_class=Connection,
            kwargs={"row_factory": dict_row},
            min_size=_CONNECTIONS,
            open=False,
        )
        self.changes = AccountChanges()
        self.stream_reads = asyncio.Semaphore(_STREAM_CONNECTIONS)
        """Held while a stream uses a connection, so that streams never keep Orders waiting."""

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
            cursor = await connection.execute(ROLE_ESCAPES_ISOLATION)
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
        is_snapshot: bool = False,
    ) -> AsyncIterator[Connection]:
        """Run one transaction that sees only the rows its scope allows.

        With no scope it sees no Account-scoped rows at all. With `is_snapshot` it only reads, and
        everything it reads is as of one moment.
        """
        changed_account_id: UUID | None = None
        try:
            async with self._pool.connection() as connection:
                connection.changed_account_id = None
                if is_snapshot:
                    await connection.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    )
                await _set_scope(
                    connection, user_id=user_id, account_id=account_id, api_key_hash=api_key_hash
                )
                yield connection
                changed_account_id = connection.changed_account_id
        finally:
            # Also after a failed commit, which may have gone through all the same.
            if changed_account_id is not None:
                self.changes.announce(changed_account_id)

    @asynccontextmanager
    async def account_transaction(
        self, principal: Principal, account_id: UUID, *, is_snapshot: bool = False
    ) -> AsyncIterator[Connection]:
        """Run one transaction scoped to a single Account the caller may address."""
        match principal:
            case ApiKeyPrincipal():
                if principal.account_id != account_id:
                    raise AccountNotFoundError
                async with self.transaction(
                    account_id=account_id, is_snapshot=is_snapshot
                ) as connection:
                    yield connection
            case SessionPrincipal(user_id=user_id):
                async with self.transaction(user_id=user_id, is_snapshot=is_snapshot) as connection:
                    owned = await connection.execute(
                        "SELECT 1 FROM accounts WHERE id = %s AND user_id = %s",
                        (account_id, user_id),
                    )
                    if await owned.fetchone() is None:
                        raise AccountNotFoundError
                    await _set_scope(connection, account_id=account_id)
                    yield connection

    @asynccontextmanager
    async def owner_transaction(self, principal: Principal) -> AsyncIterator[Connection]:
        """Run one transaction for what belongs to a User and not to one Account.

        `current_owner_id()` is the User in it. An API key stays scoped to its own Account.
        """
        match principal:
            case ApiKeyPrincipal(account_id=account_id):
                async with self.transaction(account_id=account_id) as connection:
                    yield connection
            case SessionPrincipal(user_id=user_id):
                async with self.transaction(user_id=user_id) as connection:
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
