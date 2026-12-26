"""Keeps the position each Trading day began with, which Daily loss is measured from (ADR 0004)."""

from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade() -> None:
    op.execute(
        """
        -- As of trading_day. Until an Account's next Trading day, zero leaves a position that was
        -- held before this column measured from Average cost, as it was so far.
        ALTER TABLE exposures
            ADD COLUMN opening_position_qty numeric NOT NULL DEFAULT 0,
            ADD COLUMN opening_average_cost numeric NOT NULL DEFAULT 0
                CHECK (opening_average_cost >= 0);
        GRANT UPDATE (opening_position_qty, opening_average_cost) ON exposures TO gateway_app;
        """
    )
