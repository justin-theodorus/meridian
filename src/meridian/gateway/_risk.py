"""An Account's risk limits, and the check of a new Order against them.

Limits are in the Quote asset, which is USDT for every symbol, so Daily loss adds up over symbols.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Self
from uuid import UUID

from fastapi import APIRouter
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, model_validator

from meridian.gateway._amounts import PositiveAmount, format_amount
from meridian.gateway._dependencies import Caller, Database, SignedInUser
from meridian.gateway._exposure import (
    EXACT_PRECISION,
    Exposure,
    read_exposures,
    trading_day_of,
)
from meridian.gateway._order_status import FINAL_STATUSES
from meridian.gateway.database import Connection
from meridian.gateway.marks import MarkSource
from meridian.gateway.venue import Side, Symbol

_ONE_UNIT = Decimal("1e-8")

router = APIRouter(prefix="/v1/accounts/{account_id}/limits", tags=["limits"])


@dataclass(frozen=True, slots=True)
class ProposedOrder:
    side: Side
    price: Decimal | None
    quantity: Decimal

    def highest_price(self, mark: Decimal | None) -> Decimal | None:
        """What to value the Order at, or None while that is unknown.

        A sell's limit price is only a floor: priced far below the market, it still fills near it.
        """
        if self.price is None:
            return mark
        if self.side is Side.BUY:
            return self.price
        return None if mark is None else max(self.price, mark)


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
    order: ProposedOrder,
    now: datetime,
) -> str | None:
    """Say which limit a new Order would break, if any.

    `exposure` is the locked Exposure of the Order's symbol, without the Order itself.
    """
    limits = await _read_limits(connection, account_id)
    with localcontext(prec=EXACT_PRECISION):
        return await _size_breach(
            connection, account_id, limits, exposure, marks, order
        ) or await _daily_loss_breach(connection, account_id, limits, exposure, marks, order, now)


async def _size_breach(
    connection: Connection,
    account_id: UUID,
    limits: RiskLimits,
    exposure: Exposure,
    marks: MarkSource,
    order: ProposedOrder,
) -> str | None:
    max_notional = limits.max_order_notional
    max_position = limits.max_position[exposure.symbol]
    if max_notional is None and max_position is None:
        return None
    mark = exposure.valuation_price(marks.mid(exposure.symbol))
    price = order.highest_price(mark)
    if price is None:
        return f"there is no price for {exposure.symbol} yet to value this Order at"
    notional = price * order.quantity
    if max_notional is not None and notional > max_notional:
        return _over("max order notional", notional, max_notional)
    if max_position is None:
        return None
    if mark is None:
        value = notional + await _open_buys_value(connection, account_id, exposure.symbol, price)
    else:
        value = _same_side_quantity(exposure, order) * mark
    return _over("max position", value, max_position) if value > max_position else None


async def _open_buys_value(
    connection: Connection, account_id: UUID, symbol: Symbol, market_price: Decimal
) -> Decimal:
    """What the open buys are worth at their own prices, for a symbol without a Mid or a fill.

    Market Orders have no price of their own, so they take `market_price`.
    """
    cursor = await connection.execute(
        """
        SELECT coalesce(sum(coalesce(price, %s) * quantity), 0) AS value FROM orders
        WHERE account_id = %s AND symbol = %s AND side = 'BUY' AND status <> ALL(%s)
        """,
        (market_price, account_id, symbol.value, [status.value for status in FINAL_STATUSES]),
    )
    row = await cursor.fetchone()
    return Decimal(0) if row is None else Decimal(row["value"])


async def _daily_loss_breach(
    connection: Connection,
    account_id: UUID,
    limits: RiskLimits,
    exposure: Exposure,
    marks: MarkSource,
    order: ProposedOrder,
    now: datetime,
) -> str | None:
    if limits.daily_loss_limit is None or _is_exempt_from_daily_loss(exposure, order):
        return None
    today = trading_day_of(now)
    exposures = await read_exposures(connection, account_id)
    pnl = sum((each.pnl(today, marks.mid(each.symbol)) for each in exposures), Decimal(0))
    # Average cost can carry a rounding error far below the smallest amount.
    loss = -pnl.quantize(_ONE_UNIT)
    if loss < limits.daily_loss_limit:
        return None
    return (
        f"daily loss limit: the loss of {format_amount(loss)} has reached "
        f"the limit of {format_amount(limits.daily_loss_limit)}"
    )


def _same_side_quantity(exposure: Exposure, order: ProposedOrder) -> Decimal:
    """The position if this Order and every open Order on its side filled, long for a buy."""
    if order.side is Side.BUY:
        return exposure.position_qty + exposure.open_buy_qty + order.quantity
    return -exposure.position_qty + exposure.open_sell_qty + order.quantity


def _is_exempt_from_daily_loss(exposure: Exposure, order: ProposedOrder) -> bool:
    """An Order that can only shrink the position is, so that a losing one can be closed."""
    return _same_side_quantity(exposure, order) <= 0


def _over(limit_name: str, value: Decimal, limit: Decimal) -> str:
    return f"{limit_name}: {format_amount(value)} is over the limit of {format_amount(limit)}"
