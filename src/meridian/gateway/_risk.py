"""An Account's risk limits, and the check of a new Order against them.

Limits are in the Quote asset, which is USDT for every symbol, so Daily loss adds up over symbols.
"""

from datetime import datetime
from decimal import Decimal, localcontext
from typing import Self
from uuid import UUID

from fastapi import APIRouter
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, model_validator

from meridian.gateway._amounts import PositiveAmount, format_amount
from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._exposure import Exposure, read_exposures, trading_day
from meridian.gateway.database import Connection
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Side, Symbol

_PRECISION = 60
_ONE_UNIT = Decimal("1e-8")

router = APIRouter(prefix="/v1/accounts/{account_id}/limits", tags=["limits"])


class RiskLimits(BaseModel):
    """Null means no limit. All are required, so that leaving one out cannot lift it unnoticed."""

    model_config = ConfigDict(extra="forbid")

    max_position: dict[Symbol, PositiveAmount | None]
    """Per symbol: the most the position plus open Orders on the same side may be worth at Mid."""
    max_order_notional: PositiveAmount | None
    daily_loss_limit: PositiveAmount | None
    """Over all symbols."""

    @model_validator(mode="after")
    def _names_every_symbol(self) -> Self:
        if self.max_position.keys() != set(Symbol):
            raise ValueError(f"max_position must name every symbol: {', '.join(Symbol)}")
        return self


@router.get("")
async def get_limits(account_id: UUID, caller: Caller, database: Database) -> RiskLimits:
    async with database.account_transaction(caller, account_id) as connection:
        return await _read_limits(connection, account_id)


@router.put("")
async def update_limits(
    account_id: UUID, body: RiskLimits, caller: SignedInUser, database: Database
) -> RiskLimits:
    """Replace the limits, for new Orders only. A Bot cannot loosen the limits it trades under."""
    async with database.account_transaction(caller, account_id) as connection:
        await connection.execute(
            """
            INSERT INTO risk_limits (account_id, max_position, max_order_notional, daily_loss_limit)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (account_id) DO UPDATE SET
                max_position = excluded.max_position,
                max_order_notional = excluded.max_order_notional,
                daily_loss_limit = excluded.daily_loss_limit,
                updated_at = now()
            """,
            (
                account_id,
                Jsonb(body.model_dump(mode="json")["max_position"]),
                body.max_order_notional,
                body.daily_loss_limit,
            ),
        )
    return body


async def _read_limits(connection: Connection, account_id: UUID) -> RiskLimits:
    cursor = await connection.execute(
        """
        SELECT max_position, max_order_notional::text, daily_loss_limit::text
        FROM risk_limits WHERE account_id = %s
        """,
        (account_id,),
    )
    row = await cursor.fetchone() or {
        "max_position": {},
        "max_order_notional": None,
        "daily_loss_limit": None,
    }
    # A symbol added since the limits were saved has none.
    max_position = {symbol: row["max_position"].get(symbol.value) for symbol in Symbol}
    return RiskLimits.model_validate({**row, "max_position": max_position})


async def find_breach(
    connection: Connection,
    account_id: UUID,
    exposure: Exposure,
    marks: MarkSource,
    *,
    side: Side,
    price: Decimal | None,
    quantity: Decimal,
    now: datetime,
) -> str | None:
    """Say which limit a new Order would break, if any.

    `exposure` is the locked Exposure of the Order's symbol, without the Order itself.
    """
    limits = await _read_limits(connection, account_id)
    with localcontext(prec=_PRECISION):
        return _order_breach(
            limits, exposure, marks.mid(exposure.symbol), side, price, quantity
        ) or await _daily_loss_breach(
            connection, account_id, limits, exposure, marks, side, quantity, now
        )


def _order_breach(
    limits: RiskLimits,
    exposure: Exposure,
    mid: Decimal | None,
    side: Side,
    price: Decimal | None,
    quantity: Decimal,
) -> str | None:
    max_position = limits.max_position[exposure.symbol]
    if limits.max_order_notional is None and max_position is None:
        return None
    mark = exposure.mark(mid)
    order_price = mark if price is None else price
    if order_price is None:
        return f"there is no price for {exposure.symbol} yet to check a market Order against"
    notional = order_price * quantity
    if limits.max_order_notional is not None and notional > limits.max_order_notional:
        return _over("max order notional", notional, limits.max_order_notional)
    if max_position is not None:
        value = _same_side_quantity(exposure, side, quantity) * (mark or order_price)
        if value > max_position:
            return _over("max position", value, max_position)
    return None


async def _daily_loss_breach(
    connection: Connection,
    account_id: UUID,
    limits: RiskLimits,
    exposure: Exposure,
    marks: MarkSource,
    side: Side,
    quantity: Decimal,
    now: datetime,
) -> str | None:
    if limits.daily_loss_limit is None or _only_reduces(exposure, side, quantity):
        return None
    today = trading_day(now)
    pnl = sum(
        (
            each.pnl(today, marks.mid(each.symbol))
            for each in await read_exposures(connection, account_id)
        ),
        Decimal(0),
    )
    # Average cost can carry a rounding error far below the smallest amount.
    loss = -pnl.quantize(_ONE_UNIT)
    if loss < limits.daily_loss_limit:
        return None
    return (
        f"daily loss limit: the loss of {format_amount(loss)} has reached "
        f"the limit of {format_amount(limits.daily_loss_limit)}"
    )


def _same_side_quantity(exposure: Exposure, side: Side, quantity: Decimal) -> Decimal:
    """The position if this Order and every open Order on its side filled, long for a buy."""
    if side is Side.BUY:
        return exposure.position_qty + exposure.open_buy_qty + quantity
    return -exposure.position_qty + exposure.open_sell_qty + quantity


def _only_reduces(exposure: Exposure, side: Side, quantity: Decimal) -> bool:
    return _same_side_quantity(exposure, side, quantity) <= 0


def _over(limit_name: str, value: Decimal, limit: Decimal) -> str:
    return f"{limit_name}: {format_amount(value)} is over the limit of {format_amount(limit)}"
