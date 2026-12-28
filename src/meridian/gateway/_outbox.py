"""The transactional outbox: bus events saved in the transaction that makes the change.

Call these last in a transaction, after every row lock it takes. They hold a lock on the Account's
events until it ends, so that one Account's outbox rows are numbered in the order they commit.
"""

from uuid import UUID, uuid4

from psycopg.rows import DictRow

from meridian.bus import (
    BusEvent,
    FillEvent,
    OrderEvent,
    Topic,
    VenueGrantEvent,
    VenueResetEvent,
    encode_event,
)
from meridian.gateway.database import Connection
from meridian.telemetry import current_traceparent, order_traceparent

_ACCOUNT_EVENTS_LOCK = 1


async def record_order_change(connection: Connection, account_id: UUID, order_id: UUID) -> None:
    """Announce the Order as it now stands."""
    cursor = await connection.execute(
        """
        SELECT id AS order_id, account_id, symbol, side, type, time_in_force, price, quantity,
               filled_quantity, status, reason, acknowledged_at, created_at, updated_at,
               traceparent
        FROM orders WHERE id = %s AND account_id = %s
        """,
        (order_id, account_id),
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError(f"the changed Order {order_id} was not found")
    traceparent = order_traceparent(row["traceparent"])
    await _append(connection, Topic.ORDERS, OrderEvent(event_id=uuid4(), **row), traceparent)


async def record_new_fill(connection: Connection, account_id: UUID, fill_id: UUID) -> None:
    cursor = await connection.execute(
        """
        SELECT f.order_id, f.account_id, o.symbol, o.side, f.venue, f.venue_fill_id, f.price,
               f.quantity, f.fee, f.fee_asset, f.filled_at, f.is_maker, o.traceparent
        FROM fills f JOIN orders o ON o.id = f.order_id
        WHERE f.id = %s AND f.account_id = %s
        """,
        (fill_id, account_id),
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError(f"the new fill {fill_id} was not found")
    traceparent = order_traceparent(row["traceparent"])
    await _append(connection, Topic.FILLS, FillEvent(event_id=uuid4(), **row), traceparent)


async def record_venue_grant(connection: Connection, account_id: UUID, grant_id: UUID) -> None:
    row = await _read_grant(connection, account_id, grant_id)
    event = VenueGrantEvent(event_id=uuid4(), **row)
    await _append(connection, Topic.FILLS, event, current_traceparent())


async def record_venue_reset(connection: Connection, account_id: UUID, grant_id: UUID) -> None:
    """Announce that a Venue reset replaced everything before it with this Venue grant."""
    row = await _read_grant(connection, account_id, grant_id)
    event = VenueResetEvent(event_id=uuid4(), **row)
    await _append(connection, Topic.FILLS, event, current_traceparent())


async def _read_grant(connection: Connection, account_id: UUID, grant_id: UUID) -> DictRow:
    cursor = await connection.execute(
        """
        SELECT g.account_id, a.venue, g.balances, g.granted_at
        FROM venue_grants g JOIN accounts a ON a.id = g.account_id
        WHERE g.id = %s AND g.account_id = %s
        """,
        (grant_id, account_id),
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError(f"the new Venue grant {grant_id} was not found")
    return row


async def _append(
    connection: Connection, topic: Topic, event: BusEvent, traceparent: str | None
) -> None:
    await connection.execute(
        "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
        (_ACCOUNT_EVENTS_LOCK, str(event.account_id)),
    )
    await connection.execute(
        """
        INSERT INTO outbox (event_id, account_id, topic, payload, traceparent)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (event.event_id, event.account_id, topic.value, encode_event(event), traceparent),
    )
    connection.changed_account_id = event.account_id
