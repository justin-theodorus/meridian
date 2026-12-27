"""Registered Backtests, each owned by a User and not by an Account."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE backtests (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id uuid NOT NULL REFERENCES users,
            created_at timestamptz NOT NULL DEFAULT now(),
            -- Of the whole registration, so that a repeat after a lost answer adds nothing.
            content_hash bytea NOT NULL,
            strategy text NOT NULL,
            -- Not jsonb, which writes a number such as 1e308 out in full.
            params json NOT NULL,
            symbols text[] NOT NULL,
            tape_start timestamptz NOT NULL,
            tape_end timestamptz NOT NULL,
            queue_model text NOT NULL CHECK (queue_model IN ('proportional', 'pessimistic')),
            tape_hash text NOT NULL,
            output_hash text NOT NULL,
            summary jsonb NOT NULL,
            -- Text to show, never a path to open (ADR 0020).
            results_location text NOT NULL,
            pnl_curve jsonb NOT NULL,
            trades jsonb NOT NULL,
            UNIQUE (user_id, content_hash)
        );
        CREATE INDEX ON backtests (user_id, created_at, id);

        -- The signed-in User, or the one who owns the Account in scope.
        CREATE FUNCTION current_owner_id() RETURNS uuid LANGUAGE sql STABLE
            RETURN coalesce(
                current_user_id(),
                (SELECT user_id FROM accounts WHERE id = current_account_id()));

        ALTER TABLE backtests ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_backtests ON backtests TO gateway_app
            USING (user_id = current_owner_id());
        GRANT SELECT, INSERT ON backtests TO gateway_app;
        """
    )
