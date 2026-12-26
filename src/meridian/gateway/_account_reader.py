"""What a Venue adapter needs from the gateway's database to act for its Accounts."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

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

    async def open_orders(self, account_id: UUID) -> list[VenueOrder]:
        """The Account's Orders that are not final, even if its Venue is not known to hold them."""
        async with self._database.transaction(account_id=account_id) as connection:
            cursor = await connection.execute(
                f"""
                SELECT {VENUE_ORDER_COLUMNS} FROM orders
                WHERE account_id = %s
                  AND status IN ('PENDING_SEND', 'ACCEPTED', 'PARTIALLY_FILLED', 'PENDING_CANCEL')
                ORDER BY created_at, id
                """,
                (account_id,),
            )
            return [venue_order(account_id, row) for row in await cursor.fetchall()]
