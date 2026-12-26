"""Lets a restarted gateway find the Orders whose send it never finished."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX orders_unacknowledged ON orders (account_id)
            WHERE acknowledged_at IS NULL AND status IN ('PENDING_SEND', 'PENDING_CANCEL');

        -- Runs as the owner, past row-level security, because no Account is chosen yet. It tells
        -- only which Accounts to look at; their Orders are then read under each Account's scope.
        CREATE FUNCTION accounts_with_unacknowledged_orders()
            RETURNS TABLE (account_id uuid, venue text)
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
            BEGIN ATOMIC
                SELECT a.id, a.venue FROM public.accounts a
                WHERE EXISTS (
                    SELECT FROM public.orders o
                    WHERE o.account_id = a.id AND o.acknowledged_at IS NULL
                      AND o.status IN ('PENDING_SEND', 'PENDING_CANCEL'));
            END;
        REVOKE EXECUTE ON FUNCTION accounts_with_unacknowledged_orders() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION accounts_with_unacknowledged_orders() TO gateway_app;
        """
    )
