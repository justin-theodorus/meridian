"""`WS /v1/market`: live top of the book, Mid and public trades, relayed from the bus.

Every message is a JSON object with the `type` `tick` and is about one symbol. It states the whole
top of the book, and has the trades since the symbol's last message. The first one per symbol is the
top of the book as it is, without trades. Messages come only when something changes.

The market is the one the live Simulator matches against. `bid`, `ask` and `mid` are null while the
Simulator has no current book. While it is stopped nothing comes, so judge the age of a price by
`published_at`. A tick can be lost, with its trades, while the bus is away. Ticks
missed while disconnected are not sent again.
"""

import asyncio
import logging
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Literal, cast
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from fastapi.requests import HTTPConnection
from pydantic import BaseModel, ConfigDict

from meridian.bus import Tick
from meridian.gateway._amounts import Amount
from meridian.gateway._dependencies import (
    Database,
    authenticate_new_websocket,
    authenticate_websocket,
    until_disconnected,
)
from meridian.gateway._ticks import FellBehindError, TickFeed, TickSubscription
from meridian.gateway.database import GatewayDatabase, Principal, SessionPrincipal
from meridian.gateway.venue import Side, Symbol

MAX_MARKET_STREAMS = 10
"""Per User for sessions, and per Account for API keys."""
REAUTHENTICATE_SECONDS = 10.0
"""How long a stream may outlive its session or API key."""

logger = logging.getLogger(__name__)

router = APIRouter()


class _FromTick(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class BookLevel(_FromTick):
    price: Amount
    quantity: Amount


class PublicTrade(_FromTick):
    side: Side
    """The aggressor's."""
    price: Amount
    quantity: Amount
    traded_at: datetime


class TickMessage(_FromTick):
    type: Literal["tick"] = "tick"
    symbol: Symbol
    published_at: datetime
    bid: BookLevel | None
    ask: BookLevel | None
    mid: Amount | None
    trades: list[PublicTrade]


def _tick_feed(connection: HTTPConnection) -> TickFeed | None:
    return cast(TickFeed | None, connection.app.state.tick_feed)


@router.websocket("/v1/market")
async def stream_market(
    websocket: WebSocket,
    database: Database,
    ticks: Annotated[TickFeed | None, Depends(_tick_feed)],
    symbol: Annotated[
        list[Symbol] | None, Query(description="Repeat for several. All of them if left out.")
    ] = None,
) -> None:
    principal = await authenticate_new_websocket(websocket, database)
    if ticks is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "There is no market data")
    owner_id = _owner_id(principal)
    if ticks.subscription_count(owner_id) >= MAX_MARKET_STREAMS:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many open market streams")
    with ticks.subscribe(owner_id, symbol or list(Symbol)) as subscription:
        await websocket.accept()
        await until_disconnected(websocket, _send_until_refused(websocket, database, subscription))


def _owner_id(principal: Principal) -> UUID:
    if isinstance(principal, SessionPrincipal):
        return principal.user_id
    return principal.account_id


async def _send_until_refused(
    websocket: WebSocket, database: GatewayDatabase, subscription: TickSubscription
) -> None:
    code, reason = status.WS_1008_POLICY_VIOLATION, "Not authenticated"
    try:
        try:
            await _send_ticks(websocket, database, subscription)
        except FellBehindError:
            code, reason = status.WS_1013_TRY_AGAIN_LATER, "Too slow to keep up"
        except psycopg.OperationalError:
            logger.exception("A market stream lost the database")
            code, reason = status.WS_1013_TRY_AGAIN_LATER, "Reconnect"
        await websocket.close(code, reason)
    except WebSocketDisconnect:
        pass  # The client left while it was being sent something.


async def _send_ticks(
    websocket: WebSocket, database: GatewayDatabase, subscription: TickSubscription
) -> None:
    """Return once the session or API key is no longer valid."""
    clock = asyncio.get_running_loop().time
    authenticate_at = clock() + REAUTHENTICATE_SECONDS
    while True:
        if clock() >= authenticate_at:
            async with database.stream_reads:
                if await authenticate_websocket(websocket, database) is None:
                    return
            authenticate_at = clock() + REAUTHENTICATE_SECONDS
        try:
            async with asyncio.timeout_at(authenticate_at):
                tick = await subscription.next()
        except TimeoutError:
            continue
        await websocket.send_text(_message(tick))


# Every stream of a symbol gets the same text.
@lru_cache(maxsize=32)
def _message(tick: Tick) -> str:
    return TickMessage.model_validate(tick).model_dump_json()
