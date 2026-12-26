"""Lets the gateway find Venue resets: which Accounts to look at, and what they traded since."""

from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.execute(
        """
        -- Says which fills came after a Venue grant. The Venue's own filled_at cannot, because its
        -- clock differs. Fills from before this column all came after the only grant there was.
        ALTER TABLE fills ADD COLUMN recorded_at timestamptz NOT NULL DEFAULT now();
        CREATE INDEX ON fills (account_id, recorded_at);

        -- Runs as the owner for the reason given at accounts_with_unacknowledged_orders().
        CREATE FUNCTION accounts_with_placed_orders()
            RETURNS TABLE (account_id uuid, venue text)
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
            BEGIN ATOMIC
                SELECT a.id, a.venue FROM public.accounts a
                WHERE EXISTS (
                    SELECT FROM public.orders o
                    WHERE o.account_id = a.id AND o.acknowledged_at IS NOT NULL);
            END;
        REVOKE EXECUTE ON FUNCTION accounts_with_placed_orders() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION accounts_with_placed_orders() TO gateway_app;
        """
    )
