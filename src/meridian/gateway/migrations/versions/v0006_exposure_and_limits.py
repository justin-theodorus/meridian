"""Exposure per Account and symbol, and the risk limits checked against it (ADR 0004)."""

from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.execute(
        """
        -- Exposure must count every Order from the first one on.
        DO $$ BEGIN
            IF EXISTS (SELECT FROM orders) THEN
                RAISE EXCEPTION 'cannot work out the Exposure of existing Orders; '
                    'start with an empty gateway database';
            END IF;
        END $$;

        CREATE TABLE exposures (
            account_id uuid NOT NULL REFERENCES accounts,
            symbol text NOT NULL,
            position_qty numeric NOT NULL DEFAULT 0,
            open_buy_qty numeric NOT NULL DEFAULT 0 CHECK (open_buy_qty >= 0),
            open_sell_qty numeric NOT NULL DEFAULT 0 CHECK (open_sell_qty >= 0),
            average_cost numeric NOT NULL DEFAULT 0 CHECK (average_cost >= 0),
            realized_pnl_today numeric NOT NULL DEFAULT 0,
            -- The day realized_pnl_today belongs to; on any later day it counts as zero.
            trading_day date,
            last_fill_price numeric CHECK (last_fill_price > 0),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (account_id, symbol)
        );

        CREATE TABLE risk_limits (
            account_id uuid PRIMARY KEY REFERENCES accounts,
            -- Symbol to amount, the amounts as strings to keep them exact.
            max_position jsonb NOT NULL,
            max_order_notional numeric(18, 8) CHECK (max_order_notional > 0),
            daily_loss_limit numeric(18, 8) CHECK (daily_loss_limit > 0),
            updated_at timestamptz NOT NULL DEFAULT now()
        );

        ALTER TABLE exposures ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON exposures TO gateway_app
            USING (account_id = current_account_id());
        ALTER TABLE risk_limits ENABLE ROW LEVEL SECURITY;
        CREATE POLICY own_account ON risk_limits TO gateway_app
            USING (account_id = current_account_id());

        GRANT SELECT, INSERT, UPDATE (
                position_qty, open_buy_qty, open_sell_qty, average_cost, realized_pnl_today,
                trading_day, last_fill_price, updated_at)
            ON exposures TO gateway_app;
        GRANT SELECT, INSERT, UPDATE (
                max_position, max_order_notional, daily_loss_limit, updated_at)
            ON risk_limits TO gateway_app;
        """
    )
