import hashlib
from datetime import datetime
from decimal import Decimal
from functools import partial
from typing import Annotated, Self, cast
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.requests import HTTPConnection
from psycopg.rows import class_row
from pydantic import (
    BaseModel,
    ConfigDict,
    model_validator,
)

from meridian.gateway._amounts import Amount, PositiveAmount
from meridian.gateway._dependencies import Caller, Database
from meridian.gateway._exposure import lock_exposure, save_exposure
from meridian.gateway._kill_switch_state import hold_kill_switches, require_released
from meridian.gateway._order_router import OrderRouter
from meridian.gateway._order_status import OrderStatus, check_transition
from meridian.gateway._outbox import record_order_change
from meridian.gateway._rate_limit import SubmitLimiter
from meridian.gateway._risk import ProposedOrder, find_breach
from meridian.gateway.database import AccountNotFoundError, Connection
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import (
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    Venue,
    VenueOrder,
    VenueOrderRef,
)
from meridian.telemetry import current_traceparent, describe_span, received_at

DEFAULT_PAGE = 100
MAX_PAGE = 500

router = APIRouter(prefix="/v1/accounts/{account_id}/orders", tags=["orders"])


IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        pattern=r"^[!-~]{1,255}$",
        description="Chosen by the client per submit and never reusable. Repeat it to retry.",
    ),
]


class NewOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: Symbol
    side: Side
    type: OrderType
    quantity: PositiveAmount
    price: PositiveAmount | None = None
    time_in_force: TimeInForce | None = None
    """A limit Order defaults to GTC. A market Order never rests, so it is always IOC."""

    @model_validator(mode="after")
    def _fits_the_order_type(self) -> Self:
        if self.type is OrderType.LIMIT and self.price is None:
            raise ValueError("a limit Order needs a price")
        if self.type is OrderType.MARKET and self.price is not None:
            raise ValueError("a market Order takes no price")
        if self.type is OrderType.MARKET and self.time_in_force is TimeInForce.GTC:
            raise ValueError("a market Order cannot be GTC")
        return self

    def effective_time_in_force(self) -> TimeInForce:
        default = TimeInForce.IOC if self.type is OrderType.MARKET else TimeInForce.GTC
        return self.time_in_force or default

    def request_hash(self) -> bytes:
        # Leaving out unset fields keeps old hashes valid when an optional field is added.
        return hashlib.sha256(self.model_dump_json(exclude_none=True).encode()).digest()


class Order(BaseModel):
    id: UUID
    symbol: Symbol
    side: Side
    type: OrderType
    time_in_force: TimeInForce
    price: Amount | None
    quantity: Amount
    filled_quantity: Amount
    status: OrderStatus
    reason: str | None
    created_at: datetime
    updated_at: datetime


ORDER_COLUMNS = """id, symbol, side, type, time_in_force, price, quantity, filled_quantity, status,
    reason, created_at, updated_at"""


def _order_router(request: Request) -> OrderRouter:
    return cast(OrderRouter, request.app.state.order_router)


def _submit_limiter(request: Request) -> SubmitLimiter:
    return cast(SubmitLimiter, request.app.state.submit_limiter)


def _mark_source(request: HTTPConnection) -> MarkSource:
    return cast(MarkSource, request.app.state.mark_source)


Router = Annotated[OrderRouter, Depends(_order_router)]
Marks = Annotated[MarkSource, Depends(_mark_source)]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=Order)
async def submit_order(
    request: Request,
    account_id: UUID,
    body: NewOrder,
    idempotency_key: IdempotencyKey,
    caller: Caller,
    database: Database,
    order_router: Router,
    submit_limiter: Annotated[SubmitLimiter, Depends(_submit_limiter)],
    marks: Marks,
    background: BackgroundTasks,
) -> Response:
    """Save the Order as PENDING_SEND, answer, then send it to the Account's Venue.

    An Order that would break a risk limit is saved as REJECTED with a reason, and never sent.

    The answer is stored with the Order, so a retry gets it back unchanged even when the Order has
    moved on since. List the Orders to see the current status.

    An engaged Kill switch, the Account's or the global one, answers 423, and nothing is saved.
    An Account that submits too fast gets 429 with a Retry-After header, and nothing is saved.
    Retries of a saved Order are not limited.
    """
    async with (
        order_router.surviving_lost_commit() as if_commit_fails,
        database.account_transaction(caller, account_id) as connection,
    ):
        await hold_kill_switches(connection, account_id)
        venue, now = await _venue_and_time(connection, account_id)
        # Held until commit, so that concurrent Orders are checked one after another.
        exposure = await lock_exposure(connection, account_id, body.symbol)
        breach = await find_breach(
            connection,
            account_id,
            exposure,
            marks,
            ProposedOrder(body.side, body.price, body.quantity),
            now,
        )
        order = _new_order(body, now, breach)
        answer = order.model_dump_json()
        if not await _insert(connection, account_id, idempotency_key, body, order, answer):
            return await _original_answer(connection, account_id, idempotency_key, body)
        # Raising rolls the insert back, so the Idempotency key stays unused.
        await require_released(connection, account_id)
        order_router.require_connected(venue)
        submit_limiter.count(account_id)
        if breach is None:
            opened = exposure.with_opened(order.side, order.quantity)
            await save_exposure(connection, account_id, opened)
        await record_order_change(connection, account_id, order.id)
        venue_order = _venue_order(account_id, order)
        if breach is None:
            if_commit_fails.append(partial(order_router.recover_submit, venue, venue_order))
    describe_span(account_id=account_id, order_id=order.id)
    if breach is not None:
        return _json(answer, status.HTTP_201_CREATED)
    background.add_task(order_router.send, venue, venue_order, received_at=received_at(request))
    return _json(answer, status.HTTP_201_CREATED)


@router.get("")
async def list_orders(
    account_id: UUID,
    caller: Caller,
    database: Database,
    order_status: Annotated[
        list[OrderStatus] | None, Query(alias="status", description="Repeat for several")
    ] = None,
    symbol: Symbol | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = DEFAULT_PAGE,
    before: Annotated[
        UUID | None, Query(description="The last Order of the previous page, for older ones")
    ] = None,
) -> list[Order]:
    """List the Account's Orders, newest first."""
    async with database.account_transaction(caller, account_id) as connection:
        cursor = connection.cursor(row_factory=class_row(Order))
        await cursor.execute(
            f"""
            SELECT {ORDER_COLUMNS} FROM orders
            WHERE account_id = %(account_id)s
              AND (%(statuses)s::text[] IS NULL OR status = ANY(%(statuses)s))
              AND (%(symbol)s::text IS NULL OR symbol = %(symbol)s)
              AND (%(before)s::uuid IS NULL OR (created_at, id) < (
                    SELECT created_at, id FROM orders
                    WHERE id = %(before)s AND account_id = %(account_id)s))
            ORDER BY created_at DESC, id DESC LIMIT %(limit)s
            """,
            {
                "account_id": account_id,
                "statuses": None if order_status is None else [each.value for each in order_status],
                "symbol": symbol and symbol.value,
                "before": before,
                "limit": limit,
            },
        )
        return await cursor.fetchall()


@router.delete("/{order_id}", status_code=status.HTTP_202_ACCEPTED)
async def cancel_order(
    account_id: UUID,
    order_id: UUID,
    caller: Caller,
    database: Database,
    order_router: Router,
    background: BackgroundTasks,
) -> Order:
    """Ask the Venue to cancel the Order, which stays PENDING_CANCEL until the Venue confirms.

    An Order whose submit got no answer is looked up first, and ends if the Venue never got it. If
    the Venue does not answer that either, repeat the request.
    """
    ref = _venue_ref(account_id, order_id)
    async with (
        order_router.surviving_lost_commit() as if_commit_fails,
        database.account_transaction(caller, account_id) as connection,
    ):
        venue, _ = await _venue_and_time(connection, account_id)
        cursor = connection.cursor(row_factory=class_row(Order))
        await cursor.execute(
            f"SELECT {ORDER_COLUMNS} FROM orders WHERE id = %s AND account_id = %s FOR UPDATE",
            (order_id, account_id),
        )
        current = await cursor.fetchone()
        if current is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
        describe_span(account_id=account_id, order_id=order_id)
        check_transition(order_id, current.status, OrderStatus.PENDING_CANCEL)
        order_router.require_connected(venue)
        await cursor.execute(
            f"""
            UPDATE orders SET status = %s, updated_at = now() WHERE id = %s AND account_id = %s
            RETURNING {ORDER_COLUMNS}
            """,
            (OrderStatus.PENDING_CANCEL.value, order_id, account_id),
        )
        canceling = await cursor.fetchone()
        await record_order_change(connection, account_id, order_id)
        if_commit_fails.append(partial(order_router.recover_cancel, venue, ref, current.symbol))
    if canceling is None:
        raise RuntimeError("the updated Order was not returned")
    background.add_task(order_router.end, venue, ref, canceling.symbol)
    return canceling


def _venue_ref(account_id: UUID, order_id: UUID) -> VenueOrderRef:
    # A UUID is 36 characters, the longest client order ID Binance allows.
    return VenueOrderRef(account_id=account_id, venue_client_order_id=str(order_id))


def _venue_order(account_id: UUID, order: Order) -> VenueOrder:
    return VenueOrder(
        ref=_venue_ref(account_id, order.id),
        symbol=order.symbol,
        side=order.side,
        type=order.type,
        time_in_force=order.time_in_force,
        price=order.price,
        quantity=order.quantity,
    )


def _json(content: str, status_code: int) -> Response:
    return Response(content, status_code, media_type="application/json")


async def _venue_and_time(connection: Connection, account_id: UUID) -> tuple[Venue, datetime]:
    cursor = await connection.execute(
        "SELECT venue, now() AS now FROM accounts WHERE id = %s", (account_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise AccountNotFoundError
    return Venue(row["venue"]), row["now"]


def _new_order(body: NewOrder, now: datetime, breach: str | None) -> Order:
    return Order(
        id=uuid4(),
        symbol=body.symbol,
        side=body.side,
        type=body.type,
        time_in_force=body.effective_time_in_force(),
        price=body.price,
        quantity=body.quantity,
        filled_quantity=Decimal(0),
        status=OrderStatus.PENDING_SEND if breach is None else OrderStatus.REJECTED,
        reason=breach,
        created_at=now,
        updated_at=now,
    )


async def _insert(
    connection: Connection,
    account_id: UUID,
    idempotency_key: str,
    body: NewOrder,
    order: Order,
    answer: str,
) -> bool:
    """Save the Order unless its Idempotency key is used, waiting for a concurrent duplicate."""
    cursor = await connection.execute(
        """
        INSERT INTO orders (
            id, account_id, venue_client_order_id, idempotency_key, request_hash, response_status,
            response_body, symbol, side, type, time_in_force, price, quantity, status, reason,
            acknowledged_at, created_at, updated_at, traceparent)
        VALUES (
            %(id)s, %(account_id)s, %(venue_client_order_id)s, %(idempotency_key)s,
            %(request_hash)s, %(response_status)s, %(response_body)s, %(symbol)s, %(side)s,
            %(type)s, %(time_in_force)s, %(price)s, %(quantity)s, %(status)s, %(reason)s,
            %(acknowledged_at)s, %(created_at)s, %(updated_at)s, %(traceparent)s)
        ON CONFLICT (account_id, idempotency_key) DO NOTHING
        """,
        {
            "id": order.id,
            "account_id": account_id,
            "venue_client_order_id": _venue_ref(account_id, order.id).venue_client_order_id,
            "idempotency_key": idempotency_key,
            "request_hash": body.request_hash(),
            "response_status": status.HTTP_201_CREATED,
            "response_body": answer,
            "symbol": order.symbol.value,
            "side": order.side.value,
            "type": order.type.value,
            "time_in_force": order.time_in_force.value,
            "price": order.price,
            "quantity": order.quantity,
            "status": order.status.value,
            "reason": order.reason,
            # A rejected Order is never sent, so nothing about it is left to find out.
            "acknowledged_at": order.created_at if order.status is OrderStatus.REJECTED else None,
            "created_at": order.created_at,
            "updated_at": order.updated_at,
            "traceparent": current_traceparent(),
        },
    )
    return cursor.rowcount == 1


async def _original_answer(
    connection: Connection, account_id: UUID, idempotency_key: str, body: NewOrder
) -> Response:
    cursor = await connection.execute(
        """
        SELECT request_hash, response_status, response_body FROM orders
        WHERE account_id = %s AND idempotency_key = %s
        """,
        (account_id, idempotency_key),
    )
    original = await cursor.fetchone()
    if original is None:
        raise RuntimeError("the Order holding the Idempotency key was not found")
    if original["request_hash"] != body.request_hash():
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This Idempotency key was used with a different body"
        )
    return _json(original["response_body"], original["response_status"])
