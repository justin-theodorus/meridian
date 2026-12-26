"""Kill switches, per Account and global: they block new Orders and cancel the open ones.

A submit holds both switches' locks shared until it commits, and engaging takes its switch's lock
alone. A submit therefore either commits first, so that its Order is canceled with the others, or
finds the switch engaged.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from enum import StrEnum
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._order_router import OpenOrderRef, OrderRouter, request_cancels
from meridian.gateway._sessions import Role
from meridian.gateway.database import Connection, GatewayDatabase, SessionPrincipal
from meridian.gateway.venue import Venue

RETRY_SECONDS = 5.0
"""How often to ask again for the cancel of an Order that a Kill switch has not ended yet."""
_CANCELS_AT_ONCE = 10
"""Per Venue, so that one that hangs does not hold up the others."""

# The first key of an advisory lock, next to `_ACCOUNT_EVENTS_LOCK` in `_outbox.py`.
_ACCOUNT_SWITCH_LOCK = 2
_GLOBAL_SWITCH_LOCK = 3

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["kill switch"])


class KillSwitchEngagedError(Exception):
    """The Account's Kill switch or the global one is engaged."""


class KillSwitchAction(StrEnum):
    ENGAGE = "engage"
    RELEASE = "release"


class KillSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: KillSwitchAction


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
    if await _is_blocked(connection, account_id):
        raise KillSwitchEngagedError


class OpenOrderCanceler:
    """Cancels what is open under an engaged Kill switch, and asks again until all of it ended."""

    def __init__(self, database: GatewayDatabase, order_router: OrderRouter) -> None:
        self._database = database
        self._order_router = order_router
        self._slots = {venue: asyncio.Semaphore(_CANCELS_AT_ONCE) for venue in Venue}

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Finish what an earlier gateway left, and keep asking, until the context ends.

        Enter it before `OrderRouter.running`, whose send recovery then finds the cancels requested
        and does not send those Orders again.
        """
        for account_id, _ in await self._accounts_to_halt():
            await self._request_cancels(account_id)
        task = asyncio.create_task(self._keep_canceling(), name="cancel under Kill switches")
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def cancel_all(self) -> None:
        """Cancel the open Orders of every Account that a switch blocks."""
        async with asyncio.TaskGroup() as cancels:
            for account_id, venue in await self._accounts_to_halt():
                try:
                    orders = await self._request_cancels(account_id)
                except Exception:
                    logger.exception(
                        "Account %s: its Orders could not be canceled; will try again", account_id
                    )
                    continue
                cancels.create_task(self.cancel(venue, orders))

    async def cancel(self, venue: Venue, orders: list[OpenOrderRef]) -> None:
        """Pass cancel requests that are already saved on to the Venue."""

        async def cancel_one(order: OpenOrderRef) -> None:
            async with self._slots[venue]:
                await self._order_router.cancel(venue, order.ref, order.symbol)

        await asyncio.gather(*(cancel_one(order) for order in orders))

    async def _keep_canceling(self) -> None:
        while True:
            try:
                await self.cancel_all()
            except Exception:
                logger.exception("The Orders under Kill switches were not all canceled")
            await asyncio.sleep(RETRY_SECONDS)

    async def _accounts_to_halt(self) -> list[tuple[UUID, Venue]]:
        async with self._database.transaction() as connection:
            cursor = await connection.execute("SELECT account_id, venue FROM accounts_to_halt()")
            return [(row["account_id"], Venue(row["venue"])) for row in await cursor.fetchall()]

    async def _request_cancels(self, account_id: UUID) -> list[OpenOrderRef]:
        async with self._database.transaction(account_id=account_id) as connection:
            await hold_kill_switches(connection, account_id)
            if not await _is_blocked(connection, account_id):
                return []  # Released since: what is open now may have been placed after that.
            return await request_cancels(connection, account_id)


def _open_order_canceler(request: Request) -> OpenOrderCanceler:
    return cast(OpenOrderCanceler, request.app.state.open_order_canceler)


Canceler = Annotated[OpenOrderCanceler, Depends(_open_order_canceler)]


async def _require_operator(caller: SignedInUser, database: Database) -> SessionPrincipal:
    async with database.transaction(user_id=caller.user_id) as connection:
        cursor = await connection.execute(
            "SELECT 1 FROM users WHERE id = %s AND role = %s",
            (caller.user_id, Role.OPERATOR.value),
        )
        if await cursor.fetchone() is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an Operator can do this")
    return caller


Operator = Annotated[SessionPrincipal, Depends(_require_operator)]


@router.get("/accounts/{account_id}/kill-switch")
async def get_kill_switch(account_id: UUID, caller: Caller, database: Database) -> KillSwitch:
    """The Account's own switch. The global one blocks the Account as well."""
    async with database.account_transaction(caller, account_id) as connection:
        return await _read(connection, account_id)


@router.post("/accounts/{account_id}/kill-switch")
async def set_kill_switch(
    account_id: UUID,
    body: KillSwitchRequest,
    caller: SignedInUser,
    database: Database,
    canceler: Canceler,
    background: BackgroundTasks,
) -> KillSwitch:
    """Engage or release the Account's Kill switch. Repeating either changes nothing.

    Engaging refuses every new submit from here on and requests the cancel of every open Order. It
    never closes a position, and cancels stay allowed. A Bot can do neither.
    """
    async with database.account_transaction(caller, account_id) as connection:
        if body.action is KillSwitchAction.RELEASE:
            await _release(connection, account_id, caller.user_id)
            return await _read(connection, account_id)
        await _engage(connection, account_id, caller.user_id)
        venue = await _venue_of(connection, account_id)
        orders = await request_cancels(connection, account_id)
        engaged = await _read(connection, account_id)
    background.add_task(canceler.cancel, venue, orders)
    return engaged


@router.get("/kill-switch")
async def get_global_kill_switch(_: Caller, database: Database) -> KillSwitch:
    async with database.transaction() as connection:
        return await _read(connection, None)


@router.post("/kill-switch")
async def set_global_kill_switch(
    body: KillSwitchRequest,
    operator: Operator,
    database: Database,
    canceler: Canceler,
    background: BackgroundTasks,
) -> KillSwitch:
    """Engage or release the Kill switch over every Account, which only an Operator can do.

    Open Orders are canceled one Account after another once this has answered. Releasing before that
    is through leaves the rest open.
    """
    async with database.transaction(user_id=operator.user_id) as connection:
        if body.action is KillSwitchAction.RELEASE:
            await _release(connection, None, operator.user_id)
            return await _read(connection, None)
        await _engage(connection, None, operator.user_id)
        engaged = await _read(connection, None)
    background.add_task(canceler.cancel_all)
    return engaged


async def _is_blocked(connection: Connection, account_id: UUID) -> bool:
    cursor = await connection.execute(
        """
        SELECT 1 FROM kill_switches
        WHERE released_at IS NULL AND (scope = 'global' OR account_id = %s) LIMIT 1
        """,
        (account_id,),
    )
    return await cursor.fetchone() is not None


async def _read(connection: Connection, account_id: UUID | None) -> KillSwitch:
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


async def _engage(connection: Connection, account_id: UUID | None, user_id: UUID) -> None:
    await _lock_alone(connection, account_id)
    await connection.execute(
        """
        INSERT INTO kill_switches (scope, account_id, engaged_at, engaged_by)
        VALUES (%s, %s, clock_timestamp(), %s)
        ON CONFLICT (account_id) WHERE released_at IS NULL DO NOTHING
        """,
        ("global" if account_id is None else "account", account_id, user_id),
    )


async def _release(connection: Connection, account_id: UUID | None, user_id: UUID) -> None:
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


async def _venue_of(connection: Connection, account_id: UUID) -> Venue:
    cursor = await connection.execute("SELECT venue FROM accounts WHERE id = %s", (account_id,))
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError(f"the Account {account_id} was not found")
    return Venue(row["venue"])
