"""The transactional outbox, which the relay publishes to the bus."""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE outbox (
            position bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            event_id uuid NOT NULL UNIQUE,
            account_id uuid NOT NULL REFERENCES accounts,
            topic text NOT NULL,
            -- Text, not jsonb, so that a redelivery carries the same bytes.
            payload text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            published_at timestamptz
        );
        CREATE INDEX ON outbox (position) WHERE published_at IS NULL;

        ALTER TABLE outbox ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON outbox TO gateway_app
            USING (account_id = current_account_id());
        -- The relay is a cross-Account job, so it has its own role (ADR 0010).
        CREATE POLICY every_account ON outbox TO gateway_relay USING (true);

        GRANT INSERT ON outbox TO gateway_app;
        GRANT SELECT, UPDATE (published_at) ON outbox TO gateway_relay;
        """
    )
