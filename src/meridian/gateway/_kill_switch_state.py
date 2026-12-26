"""The Kill switches as saved, per Account and global, and the locks that make them airtight.

A submit holds both switches' locks shared until it commits, and engaging takes its switch's lock
alone. A submit therefore either commits first, so that its Order is canceled with the others, or
finds the switch engaged.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from meridian.gateway.database import Connection

# The first key of an advisory lock, next to `_ACCOUNT_EVENTS_LOCK` in `_outbox.py`.
_ACCOUNT_SWITCH_LOCK = 2
_GLOBAL_SWITCH_LOCK = 3


class KillSwitchEngagedError(Exception):
    """The Account's Kill switch or the global one is engaged."""


class KillSwitch(BaseModel):
    is_engaged: bool
    engaged_at: datetime | None


async def hold_kill_switches(connection: Connection, account_id: UUID) -> None:
    """Keep both switches from being engaged until the transaction ends.

    Call it before taking any other lock. Engaging waits for the Account's Orders, which a fill may
    hold while it waits for an Exposure that the caller locked.
    """
    await connection.execute(
        """
        SELECT pg_advisory_xact_lock_shared(%s, 0), pg_advisory_xact_lock_shared(%s, hashtext(%s))
        """,
        (_GLOBAL_SWITCH_LOCK, _ACCOUNT_SWITCH_LOCK, str(account_id)),
    )


async def require_released(connection: Connection, account_id: UUID) -> None:
    """Raise if a switch blocks the Account. Call `hold_kill_switches` first."""
    if await is_blocked(connection, account_id):
        raise KillSwitchEngagedError


async def is_blocked(connection: Connection, account_id: UUID) -> bool:
    cursor = await connection.execute(
        """
        SELECT 1 FROM kill_switches
        WHERE released_at IS NULL AND (scope = 'global' OR account_id = %s) LIMIT 1
        """,
        (account_id,),
    )
    return await cursor.fetchone() is not None


async def read_switch(connection: Connection, account_id: UUID | None) -> KillSwitch:
    """The Account's switch, or the global one without an Account."""
    cursor = await connection.execute(
        """
        SELECT engaged_at FROM kill_switches
        WHERE released_at IS NULL AND account_id IS NOT DISTINCT FROM %s
        """,
        (account_id,),
    )
    row = await cursor.fetchone()
    return KillSwitch(
        is_engaged=row is not None, engaged_at=None if row is None else row["engaged_at"]
    )


async def engage(connection: Connection, account_id: UUID | None, user_id: UUID) -> None:
    await _lock_alone(connection, account_id)
    await connection.execute(
        """
        INSERT INTO kill_switches (scope, account_id, engaged_at, engaged_by)
        VALUES (%s, %s, clock_timestamp(), %s)
        ON CONFLICT (account_id) WHERE released_at IS NULL DO NOTHING
        """,
        ("global" if account_id is None else "account", account_id, user_id),
    )


async def release(connection: Connection, account_id: UUID | None, user_id: UUID) -> None:
    await _lock_alone(connection, account_id)
    await connection.execute(
        """
        UPDATE kill_switches SET released_at = clock_timestamp(), released_by = %s
        WHERE released_at IS NULL AND account_id IS NOT DISTINCT FROM %s
        """,
        (user_id, account_id),
    )


async def _lock_alone(connection: Connection, account_id: UUID | None) -> None:
    """Wait for the submits under way, and keep new ones waiting until the transaction ends."""
    if account_id is None:
        await connection.execute("SELECT pg_advisory_xact_lock(%s, 0)", (_GLOBAL_SWITCH_LOCK,))
        return
    await connection.execute(
        "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_ACCOUNT_SWITCH_LOCK, str(account_id))
    )
