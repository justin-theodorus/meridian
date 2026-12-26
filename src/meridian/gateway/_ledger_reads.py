"""Balances and positions, which the Ledger keeps (ADR 0002), next to the gateway's own Exposure."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from meridian.gateway._dependencies import Caller, Database
from meridian.gateway._exposure import read_exposures
from meridian.gateway._ledger_client import LedgerClient
from meridian.gateway.database import Connection
from meridian.gateway.venue import Symbol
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
    return {
        each.symbol.value: Exposure(each.position_qty, each.open_buy_qty, each.open_sell_qty)
        for each in await read_exposures(connection, account_id)
        # A symbol whose every Order was rejected has a row too.
        if each.last_fill_price is not None or each.open_buy_qty or each.open_sell_qty
    }
