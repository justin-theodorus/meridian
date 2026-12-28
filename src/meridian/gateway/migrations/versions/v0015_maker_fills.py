"""Keeps whether an Order was the maker of each of its fills."""

from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.execute(
        """
        -- NULL if the Venue did not say, and for fills from before this migration.
        ALTER TABLE fills ADD COLUMN is_maker boolean;
        """
    )
