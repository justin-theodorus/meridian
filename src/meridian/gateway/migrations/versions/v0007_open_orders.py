"""Lets a restarted gateway find the Accounts whose Orders may have moved on at their Venue."""

from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX orders_open ON orders (account_id)
            WHERE status IN ('PENDING_SEND', 'ACCEPTED', 'PARTIALLY_FILLED', 'PENDING_CANCEL');

        -- Runs as the owner for the reason given at accounts_with_unacknowledged_orders().
        CREATE FUNCTION accounts_with_open_orders()
            RETURNS TABLE (account_id uuid, venue text)
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
            BEGIN ATOMIC
                SELECT a.id, a.venue FROM public.accounts a
                WHERE EXISTS (
                    SELECT FROM public.orders o
                    WHERE o.account_id = a.id
                      AND o.status IN (
                        'PENDING_SEND', 'ACCEPTED', 'PARTIALLY_FILLED', 'PENDING_CANCEL'));
            END;
        REVOKE EXECUTE ON FUNCTION accounts_with_open_orders() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION accounts_with_open_orders() TO gateway_app;
        """
    )
