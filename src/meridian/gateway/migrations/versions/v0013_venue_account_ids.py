"""Lets one Venue account back at most one Account, whichever API key it was created with."""

from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    op.execute(
        """
        -- The Venue's own ID of the Venue account. A unique constraint also sees the rows that
        -- row-level security hides, so it holds across Users.
        ALTER TABLE accounts
            ADD COLUMN venue_account_id text,
            ADD CONSTRAINT one_account_per_venue_account UNIQUE (venue, venue_account_id),
            -- NOT VALID: Accounts from before this migration have no ID, because only the Venue
            -- knows it.
            ADD CONSTRAINT external_venue_has_account_id
                CHECK ((venue = 'simulator') = (venue_account_id IS NULL)) NOT VALID;
        """
    )
