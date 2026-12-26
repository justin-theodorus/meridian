"""Balances and positions, which the Ledger keeps (ADR 0002), next to the gateway's own Exposure."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from psycopg.rows import class_row
from pydantic import BaseModel

from meridian.gateway._dependencies import Caller, Database
from meridian.gateway._ledger_client import LedgerClient
from meridian.gateway._order_status import FINAL_STATUSES
from meridian.gateway.database import Connection
from meridian.gateway.venue import Side, Symbol
from meridian.ledger import Amount, AssetBalance, Position

router = APIRouter(prefix="/v1/accounts/{account_id}", tags=["ledger"])


@dataclass(frozen=True, slots=True)
class Exposure:
    """The filled position and the open Orders, both as the gateway knows them now."""

    position_quantity: Amount
    open_buy_quantity: Amount
    open_sell_quantity: Amount


class AccountPosition(BaseModel):
    symbol: Symbol
    quantity: Amount
    """From the Ledger, so it can lag behind the Exposure's position for a moment."""
    average_cost: Amount | None
    exposure: Exposure


@dataclass(frozen=True, slots=True)
class _SymbolExposure(Exposure):
    symbol: str


_NO_EXPOSURE = Exposure(Decimal(0), Decimal(0), Decimal(0))


def _ledger(request: Request) -> LedgerClient:
    return cast(LedgerClient, request.app.state.ledger)


Ledger = Annotated[LedgerClient, Depends(_ledger)]


@router.get("/balances")
async def get_balances(
    account_id: UUID, caller: Caller, database: Database, ledger: Ledger
) -> list[AssetBalance]:
    """What the Account holds per Asset, as booked by the Ledger shortly after each fill."""
    async with database.account_transaction(caller, account_id):
        pass  # Refuses an Account that the caller may not address.
    return await ledger.balances(account_id)


@router.get("/positions")
async def get_positions(
    account_id: UUID, caller: Caller, database: Database, ledger: Ledger
) -> list[AccountPosition]:
    """The Account's position and Exposure in every symbol it has traded or has open Orders in."""
    # Over before the Ledger is asked, so that a slow Ledger holds no database connection.
    async with database.account_transaction(caller, account_id) as connection:
        exposures = await _read_exposures(connection, account_id)
    positions = {position.symbol: position for position in await ledger.positions(account_id)}
    return [
        _join(symbol, positions.get(symbol), exposures.get(symbol, _NO_EXPOSURE))
        for symbol in sorted(positions.keys() | exposures.keys())
    ]


def _join(symbol: str, position: Position | None, exposure: Exposure) -> AccountPosition:
    return AccountPosition(
        symbol=Symbol(symbol),
        quantity=Decimal(0) if position is None else position.quantity,
        average_cost=None if position is None else position.average_cost,
        exposure=exposure,
    )


async def _read_exposures(connection: Connection, account_id: UUID) -> dict[str, Exposure]:
    """Worked out from the Account's Orders, whose filled quantities change with every fill."""
    cursor = connection.cursor(row_factory=class_row(_SymbolExposure))
    await cursor.execute(
        """
        SELECT symbol,
               sum(CASE side WHEN %(buy)s THEN filled_quantity ELSE -filled_quantity END)
                   AS position_quantity,
               coalesce(sum(open_quantity) FILTER (WHERE side = %(buy)s), 0) AS open_buy_quantity,
               coalesce(sum(open_quantity) FILTER (WHERE side = %(sell)s), 0) AS open_sell_quantity
        FROM (SELECT symbol, side, filled_quantity,
                     CASE WHEN status = ANY(%(final)s) THEN 0 ELSE quantity - filled_quantity END
                         AS open_quantity
              FROM orders WHERE account_id = %(account_id)s) AS own
        WHERE open_quantity > 0 OR filled_quantity > 0 GROUP BY symbol
        """,
        {
            "account_id": account_id,
            "buy": Side.BUY.value,
            "sell": Side.SELL.value,
            "final": [status.value for status in FINAL_STATUSES],
        },
    )
    return {row.symbol: row for row in await cursor.fetchall()}
