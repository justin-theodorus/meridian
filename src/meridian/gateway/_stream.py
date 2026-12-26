"""`WS /v1/stream`: one Account's Orders, fills, positions and P&L (ADR 0012).

Every message is a JSON object with a `type`:

- `order` and `fill` report one change each, in the order the changes were committed.
- `positions` states every position and the P&L as they are after the messages before it. It
  follows any `order` or `fill` that changed them, and is sent again when the Mid moves the P&L.
- `snapshot` replaces all a client knows of the Account's open Orders and recent fills.

`snapshot`, `order` and `fill` carry a `cursor`. A client reconnects with `after` set to the last
one it received, and first gets everything since then, once. A stream without `after`, or with one
that cannot be resumed from, starts with a `snapshot` instead. `positions` always comes next.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import anyio
import psycopg
from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from psycopg.rows import class_row
from pydantic import BaseModel

from meridian.bus import FillEvent, OrderEvent, decode_event
from meridian.gateway._account_reader import IS_OPEN
from meridian.gateway._amounts import ONE_UNIT, Amount
from meridian.gateway._dependencies import Database, authenticate_websocket
from meridian.gateway._exposure import EXACT_PRECISION, Exposure, read_exposures, trading_day_of
from meridian.gateway._orders import ORDER_COLUMNS, Marks, Order
from meridian.gateway.database import Connection, GatewayDatabase, Principal, SessionPrincipal
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Side, Symbol

BATCH_SIZE = 500
SNAPSHOT_FILLS = 100
MAX_STREAMS_PER_ACCOUNT = 10
PNL_REFRESH_SECONDS = 1.0
"""How often the P&L is worked out again while there are no events."""
REAUTHENTICATE_SECONDS = 10.0
"""How long a stream may outlive its session or API key."""

logger = logging.getLogger(__name__)

router = APIRouter()


class Fill(BaseModel):
    venue_fill_id: str
    order_id: UUID
    symbol: Symbol
    side: Side
    price: Amount
    quantity: Amount
    fee: Amount
    fee_asset: str
    filled_at: datetime


class LivePosition(BaseModel):
    """What the gateway's own Exposure says, which can be ahead of the Ledger for a moment."""

    symbol: Symbol
    quantity: Amount
    average_cost: Amount | None
    """None when nothing is held."""
    open_buy_quantity: Amount
    open_sell_quantity: Amount
    valuation_price: Amount | None
    """The Mid, or the Account's last fill price while there is none."""
    realized_pnl_today: Amount
    unrealized_pnl: Amount


class SnapshotMessage(BaseModel):
    type: Literal["snapshot"] = "snapshot"
    cursor: str
    orders: list[Order]
    """Every open Order, oldest first."""
    fills: list[Fill]
    """The latest ones, oldest first."""


class OrderMessage(BaseModel):
    type: Literal["order"] = "order"
    cursor: str
    order: Order


class FillMessage(BaseModel):
    type: Literal["fill"] = "fill"
    cursor: str
    fill: Fill


class PositionsMessage(BaseModel):
    type: Literal["positions"] = "positions"
    positions: list[LivePosition]
    realized_pnl_today: Amount
    """Over all symbols, like `unrealized_pnl`. Neither includes fees."""
    unrealized_pnl: Amount


type Message = SnapshotMessage | OrderMessage | FillMessage | PositionsMessage


@dataclass(frozen=True, slots=True)
class _Batch:
    messages: Sequence[OrderMessage | FillMessage]
    cursor: int
    exposures: Sequence[Exposure] | None
    """As they are after the last event, or None while there may be more events to read."""


@router.websocket("/v1/stream")
async def stream_account(
    websocket: WebSocket,
    database: Database,
    marks: Marks,
    account_id: Annotated[
        UUID | None, Query(description="Required with a session. An API key has only one.")
    ] = None,
    after: Annotated[str | None, Query(description="The last cursor received")] = None,
) -> None:
    _refuse_foreign_origin(websocket)
    principal = await authenticate_websocket(websocket, database)
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    if account_id is None:
        if isinstance(principal, SessionPrincipal):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "account_id is required")
        account_id = principal.account_id
    async with database.account_transaction(principal, account_id):
        pass  # Refuses an Account that the caller may not address.
    if database.changes.watcher_count(account_id) >= MAX_STREAMS_PER_ACCOUNT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "This Account has too many open streams"
        )
    # Watching before the first read, so that no change falls in between.
    with database.changes.watch(account_id) as changed:
        await websocket.accept()
        await _AccountStream(websocket, database, marks, principal, account_id, changed).run(after)


def _refuse_foreign_origin(websocket: WebSocket) -> None:
    """Browsers let any page open a WebSocket, and may add the session cookie to it."""
    origin = websocket.headers.get("origin")
    if origin is None or "authorization" in websocket.headers:
        return
    if urlsplit(origin).netloc.lower() != websocket.headers.get("host", "").lower():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed from this origin")


class _AccountStream:
    def __init__(
        self,
        websocket: WebSocket,
        database: GatewayDatabase,
        marks: MarkSource,
        principal: Principal,
        account_id: UUID,
        changed: asyncio.Event,
    ) -> None:
        self._websocket = websocket
        self._database = database
        self._marks = marks
        self._principal = principal
        self._account_id = account_id
        self._changed = changed

    async def run(self, after: str | None) -> None:
        """Send messages until the client leaves or the gateway has to end the stream."""
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._wait_for_disconnect, tasks.cancel_scope)
            await self._send_until_refused(after)
            tasks.cancel_scope.cancel()

    async def _wait_for_disconnect(self, stream: anyio.CancelScope) -> None:
        # What a client sends is ignored.
        while (await self._websocket.receive())["type"] != "websocket.disconnect":
            pass
        stream.cancel()

    async def _send_until_refused(self, after: str | None) -> None:
        code, reason = status.WS_1008_POLICY_VIOLATION, "Not authenticated"
        try:
            try:
                await self._send_messages(after)
            except psycopg.OperationalError:
                logger.exception("Account %s: its stream lost the database", self._account_id)
                code, reason = status.WS_1013_TRY_AGAIN_LATER, "Reconnect with the last cursor"
            await self._websocket.close(code, reason)
        except WebSocketDisconnect:
            pass  # The client left while it was being sent something.

    async def _send_messages(self, after: str | None) -> None:
        """Return once the session or API key is no longer valid."""
        clock = asyncio.get_running_loop().time
        authenticate_at = clock() + REAUTHENTICATE_SECONDS
        exposures: Sequence[Exposure] = ()
        last_positions: PositionsMessage | None = None
        cursor = await self._start(after)
        has_events = True
        while True:
            if clock() >= authenticate_at:
                if not await self._is_still_authenticated():
                    return
                authenticate_at = clock() + REAUTHENTICATE_SECONDS
                # A commit cut off by a lost connection can go through after it was announced.
                has_events = True
            if has_events:
                self._changed.clear()
                batch = await self._read(cursor)
                for message in batch.messages:
                    await self._send(message)
                cursor = batch.cursor
                if batch.exposures is None:
                    continue
                exposures = batch.exposures
            positions = _positions_message(exposures, self._marks, datetime.now(UTC))
            if positions != last_positions:
                await self._send(positions)
                last_positions = positions
            has_events = await _is_set_within(
                self._changed, min(PNL_REFRESH_SECONDS, REAUTHENTICATE_SECONDS)
            )

    async def _start(self, after: str | None) -> int:
        """Return the position to read on from, after sending a snapshot unless `after` is one."""
        async with self._reading() as connection:
            position = await _find_position(connection, self._account_id, after)
            if position is not None:
                return position
            position, snapshot = await _read_snapshot(connection, self._account_id)
        await self._send(snapshot)
        return position

    async def _read(self, cursor: int) -> _Batch:
        async with self._reading() as connection:
            return await _read_batch(connection, self._account_id, cursor)

    @asynccontextmanager
    async def _reading(self) -> AsyncIterator[Connection]:
        async with (
            self._database.stream_reads,
            self._database.account_transaction(
                self._principal, self._account_id, is_snapshot=True
            ) as connection,
        ):
            yield connection

    async def _is_still_authenticated(self) -> bool:
        async with self._database.stream_reads:
            return await authenticate_websocket(self._websocket, self._database) is not None

    async def _send(self, message: Message) -> None:
        await self._websocket.send_text(message.model_dump_json())


async def _is_set_within(event: asyncio.Event, seconds: float) -> bool:
    try:
        async with asyncio.timeout(seconds):
            return await event.wait()
    except TimeoutError:
        return False


async def _find_position(
    connection: Connection, account_id: UUID, cursor: str | None
) -> int | None:
    """The cursor's outbox position, or None if this Account's stream cannot resume from it."""
    if cursor is None or not re.fullmatch(r"[0-9]{1,18}", cursor):
        return None
    if int(cursor) == 0:  # From before the Account's first event.
        return 0
    found = await connection.execute(
        "SELECT position FROM outbox WHERE account_id = %s AND position = %s",
        (account_id, int(cursor)),
    )
    row = await found.fetchone()
    return None if row is None else int(row["position"])


async def _read_snapshot(connection: Connection, account_id: UUID) -> tuple[int, SnapshotMessage]:
    latest = await connection.execute(
        "SELECT coalesce(max(position), 0) AS position FROM outbox WHERE account_id = %s",
        (account_id,),
    )
    row = await latest.fetchone()
    if row is None:
        raise RuntimeError("the latest outbox position was not returned")
    orders = connection.cursor(row_factory=class_row(Order))
    await orders.execute(
        f"""
        SELECT {ORDER_COLUMNS} FROM orders
        WHERE account_id = %s AND {IS_OPEN} ORDER BY created_at, id
        """,
        (account_id,),
    )
    fills = connection.cursor(row_factory=class_row(Fill))
    await fills.execute(
        """
        SELECT f.venue_fill_id, f.order_id, o.symbol, o.side, f.price, f.quantity, f.fee,
               f.fee_asset, f.filled_at
        FROM fills f JOIN orders o ON o.id = f.order_id
        WHERE f.account_id = %s ORDER BY f.recorded_at DESC, f.id DESC LIMIT %s
        """,
        (account_id, SNAPSHOT_FILLS),
    )
    snapshot = SnapshotMessage(
        cursor=str(row["position"]),
        orders=await orders.fetchall(),
        fills=(await fills.fetchall())[::-1],
    )
    return row["position"], snapshot


async def _read_batch(connection: Connection, account_id: UUID, cursor: int) -> _Batch:
    found = await connection.execute(
        """
        SELECT position, payload FROM outbox
        WHERE account_id = %s AND position > %s ORDER BY position LIMIT %s
        """,
        (account_id, cursor, BATCH_SIZE),
    )
    rows = await found.fetchall()
    messages = [_event_message(row["position"], row["payload"]) for row in rows]
    is_caught_up = len(rows) < BATCH_SIZE
    return _Batch(
        messages=[message for message in messages if message is not None],
        cursor=rows[-1]["position"] if rows else cursor,
        exposures=await read_exposures(connection, account_id) if is_caught_up else None,
    )


def _event_message(position: int, payload: str) -> OrderMessage | FillMessage | None:
    """None for a Venue grant or reset, which shows only in the Orders and positions."""
    match decode_event(payload.encode()):
        case OrderEvent() as event:
            fields = event.model_dump(include=set(Order.model_fields))
            return OrderMessage(cursor=str(position), order=Order(id=event.order_id, **fields))
        case FillEvent() as event:
            fill = Fill(**event.model_dump(include=set(Fill.model_fields)))
            return FillMessage(cursor=str(position), fill=fill)
        case _:
            return None


def _positions_message(
    exposures: Sequence[Exposure], marks: MarkSource, now: datetime
) -> PositionsMessage:
    today = trading_day_of(now)
    used = sorted((each for each in exposures if not each.is_unused), key=lambda each: each.symbol)
    mids = {each.symbol: marks.mid(each.symbol) for each in used}
    with localcontext(prec=EXACT_PRECISION):
        realized = sum((each.realized_pnl(today) for each in used), Decimal(0))
        unrealized = sum((each.unrealized_pnl(mids[each.symbol]) for each in used), Decimal(0))
    return PositionsMessage(
        positions=[
            LivePosition(
                symbol=each.symbol,
                quantity=each.position_qty,
                average_cost=_rounded(each.average_cost) if each.position_qty else None,
                open_buy_quantity=each.open_buy_qty,
                open_sell_quantity=each.open_sell_qty,
                valuation_price=each.valuation_price(mids[each.symbol]),
                realized_pnl_today=_rounded(each.realized_pnl(today)),
                unrealized_pnl=_rounded(each.unrealized_pnl(mids[each.symbol])),
            )
            for each in used
        ],
        realized_pnl_today=_rounded(realized),
        unrealized_pnl=_rounded(unrealized),
    )


def _rounded(value: Decimal) -> Decimal:
    """To the smallest amount, because Average cost does not always divide evenly."""
    with localcontext(prec=EXACT_PRECISION):
        return value.quantize(ONE_UNIT) + 0  # Adding zero turns -0 into 0.
