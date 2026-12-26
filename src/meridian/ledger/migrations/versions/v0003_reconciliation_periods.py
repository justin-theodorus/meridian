"""Reconciliation periods, and the booking of the Venue resets held back until now."""

from typing import cast

from alembic import op
from psycopg.rows import dict_row

from meridian.bus import Connection, decode_event
from meridian.ledger._posting import book_event

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.execute(
        """
        -- First, as in a consumer that still runs: the other order could deadlock with it.
        LOCK TABLE held_events IN ACCESS EXCLUSIVE MODE;

        -- Only Accounts on an external Venue have periods: a Venue grant starts the first.
        CREATE TABLE reconciliation_periods (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner_account_id uuid NOT NULL,
            started_at timestamptz NOT NULL,
            ended_at timestamptz,
            -- The last entry before the period; NULL when there is none.
            follows_entry_id bigint,
            FOREIGN KEY (follows_entry_id, owner_account_id)
                REFERENCES journal_entries (id, owner_account_id)
        );
        CREATE INDEX ON reconciliation_periods (owner_account_id, id);
        CREATE UNIQUE INDEX one_current_period ON reconciliation_periods (owner_account_id)
            WHERE ended_at IS NULL;

        ALTER TABLE reconciliation_periods ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON reconciliation_periods TO ledger_app
            USING (owner_account_id = current_account_id());
        GRANT SELECT, INSERT, UPDATE (ended_at) ON reconciliation_periods TO ledger_app;

        INSERT INTO reconciliation_periods (owner_account_id, started_at, follows_entry_id)
        SELECT owner_account_id, occurred_at, id FROM journal_entries WHERE kind = 'venue_grant'
        ORDER BY id;
        """
    )
    _book_held_events()
    op.execute("DROP TABLE held_events")


def _book_held_events() -> None:
    connection = cast(Connection, op.get_bind().connection.driver_connection)
    original_row_factory = connection.row_factory
    connection.row_factory = dict_row
    try:
        held = connection.execute("SELECT payload FROM held_events ORDER BY position").fetchall()
        for row in held:
            book_event(connection, decode_event(row["payload"].encode()))
    finally:
        connection.row_factory = original_row_factory
    # Check the entries now: a later migration of this transaction cannot alter a table whose
    # checks are still pending.
    connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
    connection.execute("SET CONSTRAINTS ALL DEFERRED")
