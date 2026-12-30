"""Setting the Kill switches, canceling what is open under one, and repeating every cancel."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._kill_switch_state import (
    KillSwitch,
    engage,
    hold_kill_switches,
    is_blocked,
    read_switch,
    release,
)
from meridian.gateway._order_router import OrderRouter, request_cancels
from meridian.gateway._saved_cancels import OpenOrderRef
from meridian.gateway._sessions import Role
from meridian.gateway.database import Connection, GatewayDatabase, SessionPrincipal
from meridian.gateway.venue import Venue

RETRY_SECONDS = 5.0
"""How often to look for Orders that an engaged Kill switch left open, and for cancels that are due
again."""
_CANCELS_AT_ONCE_PER_VENUE = 50
_CANCELS_AT_ONCE_PER_ACCOUNT = 5
"""Keeps an Account with very many open Orders from holding up the others."""

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["kill switch"])


class KillSwitchAction(StrEnum):
    ENGAGE = "engage"
    RELEASE = "release"


class KillSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: KillSwitchAction


class OpenOrderCanceler:
    """Cancels what is open under an engaged Kill switch, and repeats every saved cancel, whoever
    asked for it, until its Order ended or its Venue does not know the Order."""

    def __init__(self, database: GatewayDatabase, order_router: OrderRouter) -> None:
        self._database = database
        self._order_router = order_router
        self._slots = {venue: asyncio.Semaphore(_CANCELS_AT_ONCE_PER_VENUE) for venue in Venue}

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Finish what an earlier gateway left, and keep asking, until the context ends."""
        # Tasks per Venue, so that a Venue that hangs does not hold up the others, and repeats that
        # hang do not hold up a Kill switch.
        tasks = [
            asyncio.create_task(work, name=f"{purpose} at {venue}")
            for venue in Venue
            for purpose, work in (
                ("cancel under Kill switches", self._keep_canceling(venue)),
                ("repeat cancels", self._keep_repeating(venue)),
            )
        ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel_all(self) -> None:
        """Cancel the open Orders of every Account that a switch blocks."""
        await asyncio.gather(*(self._cancel_under_switches(venue) for venue in Venue))

    def expect(self, venue: Venue, orders: list[OpenOrderRef]) -> None:
        """Have cancels passed on even if their commit loses its answer. Call it before that."""
        self._order_router.expect_cancels(venue, orders)

    async def cancel(self, venue: Venue, orders: list[OpenOrderRef]) -> None:
        """Pass one Account's cancel requests, which are already saved, on to its Venue."""
        account_slots = asyncio.Semaphore(_CANCELS_AT_ONCE_PER_ACCOUNT)

        async def cancel_one(order: OpenOrderRef) -> None:
            async with account_slots, self._slots[venue]:
                await self._order_router.end(venue, order.ref, order.symbol)

        await asyncio.gather(*(cancel_one(order) for order in orders))

    async def _cancel_under_switches(self, venue: Venue, *, is_repeat: bool = False) -> None:
        """Cancel every open Order, or with `is_repeat` only those not asked for before."""
        async with asyncio.TaskGroup() as cancels:
            for account_id in await self._accounts_to_halt(venue):
                try:
                    orders = await self._request_cancels(venue, account_id, is_repeat=is_repeat)
                except Exception:
                    logger.exception(
                        "Account %s: its Orders could not be canceled; will try again", account_id
                    )
                    continue
                cancels.create_task(self.cancel(venue, orders))

    async def _keep_canceling(self, venue: Venue) -> None:
        while True:
            try:
                await self._cancel_under_switches(venue, is_repeat=True)
            except Exception:
                logger.exception("The Orders under Kill switches at %s are not canceled", venue)
            await asyncio.sleep(RETRY_SECONDS)

    async def _keep_repeating(self, venue: Venue) -> None:
        is_loaded = False
        while True:
            try:
                if not is_loaded:
                    await self._order_router.load_saved_cancels(venue)
                    is_loaded = True
                await self._repeat_cancels(venue)
            except Exception:
                logger.exception("The saved cancels at %s are not repeated", venue)
            await asyncio.sleep(RETRY_SECONDS)

    async def _repeat_cancels(self, venue: Venue) -> None:
        accounts = await self._order_router.due_cancels(venue)
        await asyncio.gather(*(self.cancel(venue, orders) for orders in accounts))

    async def _accounts_to_halt(self, venue: Venue) -> list[UUID]:
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                "SELECT account_id FROM accounts_to_halt() WHERE venue = %s", (venue.value,)
            )
            return [row["account_id"] for row in await cursor.fetchall()]

    async def _request_cancels(
        self, venue: Venue, account_id: UUID, *, is_repeat: bool
    ) -> list[OpenOrderRef]:
        async with self._database.transaction(account_id=account_id) as connection:
            await hold_kill_switches(connection, account_id)
            if not await is_blocked(connection, account_id):
                return []  # Released since: what is open now may have been placed after that.
            orders = await request_cancels(connection, account_id)
            if is_repeat:
                orders = [each for each in orders if not self._order_router.is_canceling(each.ref)]
            # Before the commit, whose answer can be lost.
            self.expect(venue, orders)
            return orders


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
        return await read_switch(connection, account_id)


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
            await release(connection, account_id, caller.user_id)
            return await read_switch(connection, account_id)
        await engage(connection, account_id, caller.user_id)
        venue = await _venue_of(connection, account_id)
        orders = await request_cancels(connection, account_id)
        engaged = await read_switch(connection, account_id)
        # Before the commit, whose answer can be lost.
        canceler.expect(venue, orders)
    background.add_task(canceler.cancel, venue, orders)
    return engaged


@router.get("/kill-switch")
async def get_global_kill_switch(_: Caller, database: Database) -> KillSwitch:
    async with database.transaction() as connection:
        return await read_switch(connection, None)


@router.post("/kill-switch")
async def set_global_kill_switch(
    body: KillSwitchRequest,
    operator: Operator,
    database: Database,
    canceler: Canceler,
    background: BackgroundTasks,
) -> KillSwitch:
    """Engage or release the Kill switch over every Account, which only an Operator can do.

    Open Orders are canceled once this has answered. Releasing before that is through can leave some
    of them open.
    """
    async with database.transaction(user_id=operator.user_id) as connection:
        if body.action is KillSwitchAction.RELEASE:
            await release(connection, None, operator.user_id)
            return await read_switch(connection, None)
        await engage(connection, None, operator.user_id)
        engaged = await read_switch(connection, None)
    background.add_task(canceler.cancel_all)
    return engaged


async def _venue_of(connection: Connection, account_id: UUID) -> Venue:
    cursor = await connection.execute("SELECT venue FROM accounts WHERE id = %s", (account_id,))
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError(f"the Account {account_id} was not found")
    return Venue(row["venue"])
