"""What external Venues gave each Account: the opening Venue grant and one per Venue reset."""

from collections.abc import Mapping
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
