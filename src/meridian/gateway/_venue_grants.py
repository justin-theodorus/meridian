"""What external Venues gave each Account: the opening Venue grant and one per Venue reset."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from meridian.gateway.database import Connection


async def save_grant(
    connection: Connection, account_id: UUID, balances: Mapping[str, Decimal]
) -> UUID:
    """Save the grant and return its ID. The caller announces it on the bus."""
    grant_id = uuid4()
    amounts = {asset: format(total, "f") for asset, total in balances.items()}
    await connection.execute(
        "INSERT INTO venue_grants (id, account_id, balances) VALUES (%s, %s, %s)",
        (grant_id, account_id, Jsonb(amounts)),
    )
    return grant_id


async def latest_grant_time(connection: Connection, account_id: UUID) -> datetime | None:
    """When the Account's current Reconciliation period started, by the gateway's record."""
    cursor = await connection.execute(
        "SELECT max(granted_at) AS granted_at FROM venue_grants WHERE account_id = %s",
        (account_id,),
    )
    row = await cursor.fetchone()
    return None if row is None else row["granted_at"]
