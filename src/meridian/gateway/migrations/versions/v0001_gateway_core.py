"""Users, sessions, Accounts and API keys, with row-level security from the start (ADR 0010).

Policies read per-transaction settings that `meridian.gateway.database` sets. An unset setting
reads as NULL, or as an empty string on a reused connection, and matches no row.
"""

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE users (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            username text NOT NULL UNIQUE,
            password_hash text NOT NULL,
            role text NOT NULL CHECK (role IN ('user', 'operator')),
            created_at timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE sessions (
            token_hash bytea PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users,
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL
        );
        CREATE INDEX ON sessions (user_id);

        CREATE TABLE accounts (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id uuid NOT NULL REFERENCES users,
            venue text NOT NULL CHECK (venue IN ('simulator')),
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX ON accounts (user_id);

        CREATE TABLE api_keys (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id uuid NOT NULL REFERENCES accounts,
            key_hash bytea NOT NULL UNIQUE,
            prefix text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            revoked_at timestamptz
        );
        CREATE INDEX ON api_keys (account_id);
        """
    )
    op.execute(
        """
        CREATE FUNCTION current_user_id() RETURNS uuid LANGUAGE sql STABLE
            RETURN nullif(current_setting('meridian.user_id', true), '')::uuid;
        CREATE FUNCTION current_account_id() RETURNS uuid LANGUAGE sql STABLE
            RETURN nullif(current_setting('meridian.account_id', true), '')::uuid;
        CREATE FUNCTION current_api_key_hash() RETURNS bytea LANGUAGE sql STABLE
            RETURN decode(nullif(current_setting('meridian.api_key_hash', true), ''), 'hex');

        ALTER TABLE accounts ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON accounts FOR SELECT TO gateway_app
            USING (id = current_account_id());
        CREATE POLICY owned_by_user ON accounts TO gateway_app
            USING (user_id = current_user_id());

        ALTER TABLE api_keys ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON api_keys TO gateway_app
            USING (account_id = current_account_id());
        -- Authentication: finds the presented key before its Account is known.
        CREATE POLICY presented_key ON api_keys FOR SELECT TO gateway_app
            USING (key_hash = current_api_key_hash());
        """
    )
    # No UPDATE on accounts: the Venue is fixed at creation.
    op.execute(
        """
        GRANT SELECT ON users TO gateway_app;
        GRANT SELECT, INSERT, DELETE ON sessions TO gateway_app;
        GRANT SELECT, INSERT ON accounts TO gateway_app;
        GRANT SELECT, INSERT, UPDATE (revoked_at) ON api_keys TO gateway_app;
        GRANT SELECT, INSERT ON users TO gateway_operator;
        """
    )
