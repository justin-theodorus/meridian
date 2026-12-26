"""Lets the gateway replay an Account's own events from the outbox to its streams (ADR 0012)."""

from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX ON outbox (account_id, position);
        GRANT SELECT (position, account_id, payload) ON outbox TO gateway_app;
        """
    )
