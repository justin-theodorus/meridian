"""Keeps how far the gateway got through a Venue's updates, so that a restart goes on there."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    op.execute(
        """
        -- Of a Venue and not of an Account, so it has no row-level security.
        CREATE TABLE venue_cursors (
            venue text PRIMARY KEY,
            position bigint NOT NULL CHECK (position >= 0),
            -- Which Tape the position is on. NULL if the Simulator did not say.
            tape_id bigint,
            saved_at timestamptz NOT NULL DEFAULT now()
        );
        GRANT SELECT, INSERT, UPDATE (position, tape_id, saved_at) ON venue_cursors TO gateway_app;
        """
    )
