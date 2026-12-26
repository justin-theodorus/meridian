"""Where an Order's trace is kept, so that a fill hours later still belongs to it (ADR 0014)."""

from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    op.execute(
        """
        -- W3C trace context. NULL without tracing, and for rows from before this migration.
        ALTER TABLE orders ADD COLUMN traceparent text;
        ALTER TABLE outbox ADD COLUMN traceparent text;
        """
    )
