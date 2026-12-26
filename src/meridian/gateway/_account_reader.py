"""What a Venue adapter needs from the gateway's database to act for its Accounts."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID

from meridian.gateway._exposure import EXACT_PRECISION
from meridian.gateway._vault import CredentialVault
from meridian.gateway.database import AccountNotFoundError, GatewayDatabase
from meridian.gateway.venue import (
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    Venue,
    VenueCredentials,
    VenueOrder,
    VenueOrderRef,
)

VENUE_ORDER_COLUMNS = "venue_client_order_id, symbol, side, type, time_in_force, price, quantity"

QUOTE_ASSET = "USDT"
"""Of every symbol."""
IS_OPEN = "status IN ('PENDING_SEND', 'ACCEPTED', 'PARTIALLY_FILLED', 'PENDING_CANCEL')"


@dataclass(frozen=True, slots=True)
class OpenOrder:
    order: VenueOrder
    filled_quantity: Decimal
    is_acknowledged: bool
    """Whether the Venue is known to have held it."""


@dataclass(frozen=True, slots=True)
class AccountRecord:
    """What the gateway has recorded of an Account on an external Venue."""

    grant_id: UUID
    """The latest Venue grant."""
    fill_count: int
    open_orders: tuple[OpenOrder, ...]
    traded: dict[str, Decimal]
    """What the fills since the grant, with their fees, added to each Asset it changed."""
    expected_balances: dict[str, Decimal]
    """The grant with `traded` added."""


def venue_order(account_id: UUID, row: Mapping[str, Any]) -> VenueOrder:
    """Rebuild what was sent, or was to be sent, from the `VENUE_ORDER_COLUMNS` of an Order."""
    return VenueOrder(
        ref=VenueOrderRef(account_id, row["venue_client_order_id"]),
        symbol=Symbol(row["symbol"]),
        side=Side(row["side"]),
        type=OrderType(row["type"]),
        time_in_force=TimeInForce(row["time_in_force"]),
        price=row["price"],
        quantity=row["quantity"],
    )


class AccountReader:
    def __init__(self, database: GatewayDatabase, vault: CredentialVault) -> None:
        self._database = database
        self._vault = vault

    async def credentials(self, account_id: UUID) -> VenueCredentials:
        async with self._database.transaction(account_id=account_id) as connection:
            cursor = await connection.execute(
                "SELECT venue_credentials_encrypted FROM accounts WHERE id = %s", (account_id,)
            )
            row = await cursor.fetchone()
        if row is None or row["venue_credentials_encrypted"] is None:
            raise AccountNotFoundError
        return self._vault.unseal(account_id, row["venue_credentials_encrypted"])

    async def with_open_orders(self, venue: Venue) -> list[UUID]:
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                "SELECT account_id FROM accounts_with_open_orders() WHERE venue = %s",
                (venue.value,),
            )
            return [row["account_id"] for row in await cursor.fetchall()]

    async def with_placed_orders(self, venue: Venue) -> list[UUID]:
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                "SELECT account_id FROM accounts_with_placed_orders() WHERE venue = %s",
                (venue.value,),
            )
            return [row["account_id"] for row in await cursor.fetchall()]

    async def oldest_placed_order(self, account_id: UUID) -> VenueOrder | None:
        """The oldest Order that the Venue must still know, unless a Venue reset wiped it.

        That is one that is open, or that was filled since the latest Venue grant. A canceled Order
        without fills may never have been placed.
        """
        async with self._database.transaction(account_id=account_id) as connection:
            cursor = await connection.execute(
                f"""
                SELECT {VENUE_ORDER_COLUMNS} FROM orders
                WHERE account_id = %(account_id)s AND acknowledged_at IS NOT NULL
                  AND ({IS_OPEN} OR id IN (
                        SELECT order_id FROM fills
                        WHERE account_id = %(account_id)s AND recorded_at > (
                            SELECT max(granted_at) FROM venue_grants
                            WHERE account_id = %(account_id)s)))
                ORDER BY created_at, id LIMIT 1
                """,
                {"account_id": account_id},
            )
            row = await cursor.fetchone()
        return None if row is None else venue_order(account_id, row)

    async def read_record(self, account_id: UUID) -> AccountRecord:
        async with self._database.transaction(account_id=account_id) as connection:
            # Counted first: a fill recorded while the rest is read then shows up as a new one.
            cursor = await connection.execute(
                "SELECT count(*) AS fills FROM fills WHERE account_id = %s", (account_id,)
            )
            counted = await cursor.fetchone()
            cursor = await connection.execute(
                """
                SELECT id, balances, granted_at FROM venue_grants
                WHERE account_id = %s ORDER BY granted_at DESC LIMIT 1
                """,
                (account_id,),
            )
            grant = await cursor.fetchone()
            if counted is None or grant is None:
                raise RuntimeError(f"Account {account_id} has no Venue grant")
            cursor = await connection.execute(
                f"""
                SELECT {VENUE_ORDER_COLUMNS}, filled_quantity,
                       acknowledged_at IS NOT NULL AS is_acknowledged
                FROM orders WHERE account_id = %s AND {IS_OPEN}
                """,
                (account_id,),
            )
            open_orders = await cursor.fetchall()
            cursor = await connection.execute(
                """
                SELECT o.symbol, o.side, f.fee_asset, sum(f.quantity) AS quantity,
                       sum(f.price * f.quantity) AS paid, sum(f.fee) AS fee
                FROM fills f JOIN orders o ON o.id = f.order_id
                WHERE f.account_id = %s AND f.recorded_at > %s
                GROUP BY o.symbol, o.side, f.fee_asset
                """,
                (account_id, grant["granted_at"]),
            )
            traded = _net(await cursor.fetchall())
        granted = {asset: Decimal(amount) for asset, amount in grant["balances"].items()}
        return AccountRecord(
            grant_id=grant["id"],
            fill_count=counted["fills"],
            open_orders=tuple(
                OpenOrder(
                    venue_order(account_id, row), row["filled_quantity"], row["is_acknowledged"]
                )
                for row in open_orders
            ),
            traded=traded,
            expected_balances=_sum([*granted.items(), *traded.items()]),
        )

    async def open_orders(self, account_id: UUID) -> list[VenueOrder]:
        """The Account's Orders that are not final, even if its Venue is not known to hold them."""
        async with self._database.transaction(account_id=account_id) as connection:
            cursor = await connection.execute(
                f"""
                SELECT {VENUE_ORDER_COLUMNS} FROM orders
                WHERE account_id = %s AND {IS_OPEN}
                ORDER BY created_at, id
                """,
                (account_id,),
            )
            return [venue_order(account_id, row) for row in await cursor.fetchall()]


def _net(fills: list[dict[str, Any]]) -> dict[str, Decimal]:
    """What the fills added to each Asset, from their totals per symbol, side and fee Asset."""
    changes: list[tuple[str, Decimal]] = []
    for fill in fills:
        coin = fill["symbol"].removesuffix(QUOTE_ASSET)
        sign = 1 if fill["side"] == Side.BUY.value else -1
        changes += [
            (coin, sign * fill["quantity"]),
            (QUOTE_ASSET, -sign * fill["paid"]),
            (fill["fee_asset"], -fill["fee"]),
        ]
    return _sum(changes)


def _sum(changes: Iterable[tuple[str, Decimal]]) -> dict[str, Decimal]:
    """The total per Asset, without those that come to nothing."""
    totals: dict[str, Decimal] = {}
    with localcontext(prec=EXACT_PRECISION):
        for asset, amount in changes:
            totals[asset] = totals.get(asset, Decimal(0)) + amount
    return {asset: total for asset, total in totals.items() if total}
