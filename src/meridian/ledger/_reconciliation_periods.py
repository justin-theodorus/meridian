"""Reconciliation periods: the spans Reconciliation never compares across (ADR 0007).

A period holds the Journal entries after `follows_entry_id`, up to and including the one that the
next period follows. Tell a booked fill's period by that and never by its time, because the Venue
does not say when it was reset.
"""

from datetime import datetime
from uuid import UUID

from meridian.bus import Connection


def start_period(connection: Connection, account_id: UUID, started_at: datetime) -> None:
    """End the Account's current period, if any, and follow it with one that has no entry yet."""
    connection.execute(
        """
        UPDATE reconciliation_periods SET ended_at = %s
        WHERE owner_account_id = %s AND ended_at IS NULL
        """,
        (started_at, account_id),
    )
    connection.execute(
        """
        INSERT INTO reconciliation_periods (owner_account_id, started_at, follows_entry_id)
        SELECT %s, %s, max(id) FROM journal_entries WHERE owner_account_id = %s
        """,
        (account_id, started_at, account_id),
    )
