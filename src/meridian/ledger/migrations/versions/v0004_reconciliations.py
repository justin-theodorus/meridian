"""Reconciliation reports, each within one Reconciliation period."""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE reconciliation_periods ADD UNIQUE (id, owner_account_id);

        CREATE TABLE reconciliations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            owner_account_id uuid NOT NULL,
            period_id bigint NOT NULL,
            source text NOT NULL CHECK (source IN ('venue_api', 'csv')),
            created_at timestamptz NOT NULL DEFAULT now(),
            matched_fills integer NOT NULL,
            earlier_fills integer NOT NULL,
            differences jsonb NOT NULL,
            FOREIGN KEY (period_id, owner_account_id)
                REFERENCES reconciliation_periods (id, owner_account_id)
        );
        CREATE INDEX ON reconciliations (owner_account_id, created_at);

        ALTER TABLE reconciliations ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON reconciliations TO ledger_app
            USING (owner_account_id = current_account_id());
        GRANT SELECT, INSERT ON reconciliations TO ledger_app;
        """
    )
