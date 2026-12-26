"""Orders with their Idempotency keys, and the fills the Venues report for them."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE orders (
            id uuid PRIMARY KEY,
            account_id uuid NOT NULL REFERENCES accounts,
            venue_client_order_id text NOT NULL UNIQUE,
            idempotency_key text NOT NULL,
            request_hash bytea NOT NULL,
            response_status smallint NOT NULL,
            -- Text, not jsonb, so that a retry gets back the same bytes.
            response_body text NOT NULL,
            symbol text NOT NULL,
            side text NOT NULL CHECK (side IN ('BUY', 'SELL')),
            type text NOT NULL CHECK (type IN ('LIMIT', 'MARKET')),
            time_in_force text NOT NULL CHECK (time_in_force IN ('GTC', 'IOC')),
            price numeric(18, 8) CHECK (price > 0),
            quantity numeric(18, 8) NOT NULL CHECK (quantity > 0),
            filled_quantity numeric(18, 8) NOT NULL DEFAULT 0
                CHECK (filled_quantity BETWEEN 0 AND quantity),
            status text NOT NULL CHECK (status IN (
                'PENDING_SEND', 'ACCEPTED', 'PARTIALLY_FILLED', 'PENDING_CANCEL',
                'FILLED', 'CANCELED', 'EXPIRED', 'REJECTED')),
            reason text,
            -- NULL until the Venue is known to hold the Order. The status alone cannot tell,
            -- because an Order can be PENDING_CANCEL before its submit is acknowledged.
            acknowledged_at timestamptz,
            created_at timestamptz NOT NULL,
            updated_at timestamptz NOT NULL,
            UNIQUE (account_id, idempotency_key),
            UNIQUE (id, account_id),
            CHECK ((type = 'LIMIT') = (price IS NOT NULL))
        );
        CREATE INDEX ON orders (account_id, created_at DESC, id DESC);

        CREATE TABLE fills (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id uuid NOT NULL,
            account_id uuid NOT NULL,
            venue text NOT NULL,
            venue_fill_id text NOT NULL,
            price numeric(18, 8) NOT NULL CHECK (price > 0),
            quantity numeric(18, 8) NOT NULL CHECK (quantity > 0),
            fee numeric NOT NULL,
            fee_asset text NOT NULL,
            filled_at timestamptz NOT NULL,
            UNIQUE (venue, venue_fill_id),
            FOREIGN KEY (order_id, account_id) REFERENCES orders (id, account_id)
        );
        CREATE INDEX ON fills (order_id);

        ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON orders TO gateway_app
            USING (account_id = current_account_id());
        ALTER TABLE fills ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON fills TO gateway_app
            USING (account_id = current_account_id());

        -- No DELETE, and no UPDATE of the key or the response: a used key is never reusable.
        GRANT SELECT, INSERT, UPDATE (
                status, filled_quantity, reason, acknowledged_at, updated_at)
            ON orders TO gateway_app;
        GRANT SELECT, INSERT ON fills TO gateway_app;
        """
    )
