"""Events the Ledger has received but cannot book yet, in the order they arrived."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE held_events (
            position bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            event_id uuid NOT NULL UNIQUE,
            owner_account_id uuid NOT NULL,
            payload text NOT NULL,
            received_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX ON held_events (owner_account_id, position);

        ALTER TABLE held_events ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON held_events TO ledger_app
            USING (owner_account_id = current_account_id());
        GRANT SELECT, INSERT ON held_events TO ledger_app;
        """
    )
