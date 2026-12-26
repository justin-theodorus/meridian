"""Kill switches, per Account and global, with a record of who engaged and released each."""

from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.execute(
        """
        -- One row each time a switch is engaged. It is engaged until the row says it was released.
        CREATE TABLE kill_switches (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            scope text NOT NULL CHECK (scope IN ('account', 'global')),
            account_id uuid REFERENCES accounts,
            engaged_at timestamptz NOT NULL DEFAULT now(),
            engaged_by uuid NOT NULL REFERENCES users,
            released_at timestamptz,
            released_by uuid REFERENCES users,
            CHECK ((scope = 'account') = (account_id IS NOT NULL)),
            CHECK ((released_at IS NULL) = (released_by IS NULL))
        );
        CREATE UNIQUE INDEX kill_switches_engaged ON kill_switches (account_id)
            NULLS NOT DISTINCT WHERE released_at IS NULL;

        CREATE FUNCTION is_operator() RETURNS boolean LANGUAGE sql STABLE
            RETURN EXISTS (
                SELECT FROM users WHERE id = current_user_id() AND role = 'operator');

        ALTER TABLE kill_switches ENABLE ROW LEVEL SECURITY;
        -- Every submit has to see the global switch.
        CREATE POLICY own_account_or_global ON kill_switches FOR SELECT TO gateway_app
            USING (account_id = current_account_id() OR scope = 'global');
        CREATE POLICY engage ON kill_switches FOR INSERT TO gateway_app
            WITH CHECK (account_id = current_account_id() OR (scope = 'global' AND is_operator()));
        -- A released row is history and never changes again.
        CREATE POLICY release ON kill_switches FOR UPDATE TO gateway_app
            USING (released_at IS NULL
                AND (account_id = current_account_id() OR (scope = 'global' AND is_operator())))
            WITH CHECK (released_at IS NOT NULL);
        GRANT SELECT, INSERT, UPDATE (released_at, released_by) ON kill_switches TO gateway_app;

        -- Runs as the owner for the reason given at accounts_with_unacknowledged_orders().
        CREATE FUNCTION accounts_to_halt()
            RETURNS TABLE (account_id uuid, venue text)
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
            BEGIN ATOMIC
                SELECT a.id, a.venue FROM public.accounts a
                WHERE EXISTS (
                    SELECT FROM public.kill_switches k
                    WHERE k.released_at IS NULL
                      AND (k.account_id = a.id OR k.scope = 'global'))
                  AND EXISTS (
                    SELECT FROM public.orders o
                    WHERE o.account_id = a.id
                      AND o.status IN (
                        'PENDING_SEND', 'ACCEPTED', 'PARTIALLY_FILLED', 'PENDING_CANCEL'));
            END;
        REVOKE EXECUTE ON FUNCTION accounts_to_halt() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION accounts_to_halt() TO gateway_app;
        """
    )
