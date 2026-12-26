"""Writing Journal entries, whatever they come from."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from meridian.bus import Connection


@dataclass(frozen=True, slots=True)
class Posting:
    kind: str
    """The kind of the Ledger account that the amount moves into, or out of when negative."""
    asset: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Entry:
    account_id: UUID
    source_event_id: UUID
    kind: str
    created_by: str
    occurred_at: datetime
    venue: str | None = None
    venue_fill_id: str | None = None


def against_funding(kind: str, asset: str, amount: Decimal) -> tuple[Posting, Posting]:
    # Not -amount, which rounds to 28 digits.
    return Posting(kind, asset, amount), Posting("funding", asset, amount.copy_negate())


def write_entry(connection: Connection, entry: Entry, postings: Sequence[Posting]) -> None:
    """Write the entry in the caller's transaction, which must be scoped to its Account."""
    row = connection.execute(
        """
        INSERT INTO journal_entries (owner_account_id, source_event_id, kind, venue, venue_fill_id,
                                     created_by, occurred_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (
            entry.account_id,
            entry.source_event_id,
            entry.kind,
            entry.venue,
            entry.venue_fill_id,
            entry.created_by,
            entry.occurred_at,
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"the Journal entry for {entry.source_event_id} was not written")
    with connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO ledger_accounts (owner_account_id, kind, asset) VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            sorted({(entry.account_id, posting.kind, posting.asset) for posting in postings}),
        )
        cursor.executemany(
            """
            INSERT INTO postings (entry_id, ledger_account_id, owner_account_id, asset, amount)
            SELECT %s, id, owner_account_id, asset, %s FROM ledger_accounts
            WHERE owner_account_id = %s AND kind = %s AND asset = %s
            """,
            [
                (row["id"], posting.amount, entry.account_id, posting.kind, posting.asset)
                for posting in postings
            ],
        )
