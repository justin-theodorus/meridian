"""The registry of Backtests, which ran elsewhere and are kept for the dashboard to show.

The P&L curve and the trades come with the registration. The gateway never opens the results
location, which is only text from a client (ADR 0020).
"""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from psycopg.rows import class_row
from psycopg.types.json import Json, Jsonb
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    ValidationError,
    model_validator,
)

from meridian.gateway._amounts import PositiveAmount, SignedAmount
from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._rate_limit import SubmitLimiter, SubmitLimitExceededError
from meridian.gateway.database import GatewayDatabase, Principal, SessionPrincipal

MAX_CURVE_POINTS = 2_000
MAX_TRADES = 5_000
MAX_BODY_BYTES = 2 * 1024 * 1024
# A sweep registers many runs in a row, and each is kept for good.
REGISTRATIONS_AT_ONCE = 120
REGISTRATIONS_WINDOW_SECONDS = 60
DEFAULT_PAGE = 50
MAX_PAGE = 200
_MAX_PARAMS_LENGTH = 10_000
_MAX_ERRORS = 20
# What JavaScript, and so the dashboard, still counts exactly.
_MAX_COUNT = 2**53 - 1

router = APIRouter(prefix="/v1/backtests", tags=["backtests"])


def _require_storable_params(params: dict[str, Any]) -> dict[str, Any]:
    # NaN and lone surrogates raise here, and Postgres stores no NUL in JSON.
    text = json.dumps(params, allow_nan=False, ensure_ascii=False)
    if len(text.encode()) > _MAX_PARAMS_LENGTH:
        raise ValueError(f"must take at most {_MAX_PARAMS_LENGTH} bytes as JSON")
    if "\\u0000" in text:
        raise ValueError("must not contain a NUL character")
    return params


Text = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00]*$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{16,128}$")]
Count = Annotated[int, Field(ge=0, le=_MAX_COUNT)]
# What a Tape's int64 nanoseconds can hold.
TapeTime = Annotated[
    AwareDatetime,
    Field(ge=datetime(1970, 1, 1, tzinfo=UTC), lt=datetime(2262, 1, 1, tzinfo=UTC)),
]


class _Body(BaseModel):
    # Every field is required, so a misspelled one is still noticed. Refusing the others would
    # build an error for each of the hundreds of thousands that fit in a body.
    model_config = ConfigDict(extra="ignore")


class BacktestSummary(_Body):
    """The figures of one run. Money is in the symbols' Quote asset."""

    maker_fee_rate: SignedAmount
    taker_fee_rate: SignedAmount
    latency_ns: Count
    pnl: SignedAmount
    """After fees."""
    max_drawdown: SignedAmount
    """The deepest fall of the P&L curve, as a positive amount."""
    sharpe: FiniteFloat | None
    turnover: SignedAmount
    fees: SignedAmount
    fill_ratio: FiniteFloat | None
    orders: Count
    refused_orders: Count
    fills: Count
    tape_records: Count
    gaps: Count


class CurvePoint(_Body):
    timestamp: TapeTime
    pnl: SignedAmount
    drawdown: SignedAmount
    """How far the P&L is below its highest point so far, as a positive amount."""


class Trade(_Body):
    fill_id: Text
    timestamp: TapeTime
    symbol: Text
    side: Literal["BUY", "SELL"]
    price: PositiveAmount
    quantity: PositiveAmount
    fee: SignedAmount


class _Run(_Body):
    strategy: Text
    params: Annotated[dict[str, Any], AfterValidator(_require_storable_params)]
    symbols: Annotated[list[Text], Field(min_length=1, max_length=50)]
    tape_start: TapeTime
    """When the first market record of the run was stamped, and `tape_end` the last."""
    tape_end: TapeTime
    queue_model: Literal["proportional", "pessimistic"]
    tape_hash: Hash
    output_hash: Hash
    summary: BacktestSummary
    results_location: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]*$")]
    """Where the Parquet files are on the machine that ran it. Only for people to read."""


class NewBacktest(_Run):
    pnl_curve: Annotated[list[CurvePoint], Field(max_length=MAX_CURVE_POINTS)]
    """A thinned-out curve if the run has more samples."""
    trades: Annotated[list[Trade], Field(max_length=MAX_TRADES)]
    """The first ones if the run has more. `summary.fills` counts them all."""

    @model_validator(mode="after")
    def _is_consistent(self) -> Self:
        if self.tape_end < self.tape_start:
            raise ValueError("tape_end must not be before tape_start")
        if len(self.trades) > self.summary.fills:
            raise ValueError("there are more trades than summary.fills")
        return self


class Backtest(_Run):
    id: UUID
    created_at: datetime


class BacktestDetail(Backtest):
    pnl_curve: list[CurvePoint]
    trades: list[Trade]


_COLUMNS = """id, created_at, strategy, params, symbols, tape_start, tape_end, queue_model,
    tape_hash, output_hash, summary, results_location"""
_BODY = {
    "requestBody": {
        "description": "The run: every field of the BacktestDetail schema but `id` and "
        f"`created_at`, with at most {MAX_CURVE_POINTS} points and {MAX_TRADES} trades.",
        "required": True,
        "content": {"application/json": {"schema": {"type": "object"}}},
    }
}


def _limiter(request: Request) -> SubmitLimiter:
    return cast(SubmitLimiter, request.app.state.backtest_limiter)


@router.post("", status_code=status.HTTP_201_CREATED, openapi_extra=_BODY)
async def register_backtest(
    request: Request,
    caller: Caller,
    database: Database,
    limiter: Annotated[SubmitLimiter, Depends(_limiter)],
) -> Backtest:
    """Register a finished run for the User. An API key registers it for its Account's owner.

    Repeating a registration returns the first one and adds nothing.
    """
    _count(limiter, await _owner_id(database, caller))
    body = await _read_body(request)
    content_hash = hashlib.sha256(body.model_dump_json().encode()).digest()
    stored = body.model_dump(mode="json")
    async with database.owner_transaction(caller) as connection:
        await connection.execute(
            """
            INSERT INTO backtests (
                user_id, content_hash, strategy, params, symbols, tape_start, tape_end,
                queue_model, tape_hash, output_hash, summary, results_location, pnl_curve, trades)
            VALUES (
                current_owner_id(), %(content_hash)s, %(strategy)s, %(params)s, %(symbols)s,
                %(tape_start)s, %(tape_end)s, %(queue_model)s, %(tape_hash)s, %(output_hash)s,
                %(summary)s, %(results_location)s, %(pnl_curve)s, %(trades)s)
            ON CONFLICT (user_id, content_hash) DO NOTHING
            """,
            {
                **stored,
                "content_hash": content_hash,
                "params": Json(stored["params"]),
                "summary": Jsonb(stored["summary"]),
                "pnl_curve": Jsonb(stored["pnl_curve"]),
                "trades": Jsonb(stored["trades"]),
            },
        )
        cursor = connection.cursor(row_factory=class_row(Backtest))
        await cursor.execute(
            f"""
            SELECT {_COLUMNS} FROM backtests
            WHERE user_id = current_owner_id() AND content_hash = %s
            """,
            (content_hash,),
        )
        backtest = await cursor.fetchone()
    if backtest is None:
        raise RuntimeError("the registered Backtest was not found")
    return backtest


@router.get("")
async def list_backtests(
    caller: SignedInUser,
    database: Database,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = DEFAULT_PAGE,
    before: Annotated[
        UUID | None, Query(description="The last Backtest of the previous page, for older ones")
    ] = None,
) -> list[Backtest]:
    """List the User's Backtests, the latest registered first."""
    async with database.owner_transaction(caller) as connection:
        cursor = connection.cursor(row_factory=class_row(Backtest))
        await cursor.execute(
            f"""
            SELECT {_COLUMNS} FROM backtests
            WHERE user_id = %(user_id)s
              AND (%(before)s::uuid IS NULL OR (created_at, id) < (
                    SELECT created_at, id FROM backtests
                    WHERE id = %(before)s AND user_id = %(user_id)s))
            ORDER BY created_at DESC, id DESC LIMIT %(limit)s
            """,
            {"user_id": caller.user_id, "before": before, "limit": limit},
        )
        return await cursor.fetchall()


@router.get("/{backtest_id}")
async def get_backtest(
    backtest_id: UUID, caller: SignedInUser, database: Database
) -> BacktestDetail:
    """One Backtest with its P&L curve and trades."""
    async with database.owner_transaction(caller) as connection:
        cursor = connection.cursor(row_factory=class_row(BacktestDetail))
        await cursor.execute(
            f"""
            SELECT {_COLUMNS}, pnl_curve, trades FROM backtests
            WHERE id = %s AND user_id = %s
            """,
            (backtest_id, caller.user_id),
        )
        backtest = await cursor.fetchone()
    if backtest is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Backtest not found")
    return backtest


async def _read_body(request: Request) -> NewBacktest:
    # Read here and not by FastAPI, which would take a body of any size, before authentication.
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"The Backtest exceeds {MAX_BODY_BYTES} bytes"
            )
    # In a thread, because thousands of trades take a while.
    return await asyncio.to_thread(_parse, bytes(body))


def _parse(body: bytes) -> NewBacktest:
    try:
        return NewBacktest.model_validate_json(body)
    except ValidationError as error:
        errors = error.errors(include_url=False, include_input=False)
        raise RequestValidationError(errors[:_MAX_ERRORS]) from None


async def _owner_id(database: GatewayDatabase, caller: Principal) -> UUID:
    if isinstance(caller, SessionPrincipal):
        return caller.user_id
    async with database.owner_transaction(caller) as connection:
        cursor = await connection.execute("SELECT current_owner_id() AS owner_id")
        row = await cursor.fetchone()
    if row is None or row["owner_id"] is None:
        raise RuntimeError("the API key's Account has no owner")
    return cast(UUID, row["owner_id"])


def _count(limiter: SubmitLimiter, owner_id: UUID) -> None:
    try:
        limiter.count(owner_id)
    except SubmitLimitExceededError as refusal:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many Backtests registered; try again later",
            headers={"Retry-After": str(refusal.retry_after_seconds)},
        ) from None
