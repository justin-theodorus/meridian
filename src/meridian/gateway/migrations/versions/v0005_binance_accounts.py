"""Accounts routed to the Binance testnet: their encrypted credentials and their Venue grants."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE accounts
            DROP CONSTRAINT accounts_venue_check,
            ADD CONSTRAINT accounts_venue_check CHECK (venue IN ('simulator', 'binance_testnet')),
            ADD COLUMN venue_credentials_encrypted bytea,
            ADD CONSTRAINT external_venue_has_credentials
                CHECK ((venue = 'simulator') = (venue_credentials_encrypted IS NULL));

        CREATE TABLE venue_grants (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id uuid NOT NULL REFERENCES accounts,
            -- Asset to amount, the amounts as strings to keep them exact.
            balances jsonb NOT NULL,
            granted_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX ON venue_grants (account_id, granted_at);

        ALTER TABLE venue_grants ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON venue_grants TO gateway_app
            USING (account_id = current_account_id());
        GRANT SELECT, INSERT ON venue_grants TO gateway_app;
        """
    )
