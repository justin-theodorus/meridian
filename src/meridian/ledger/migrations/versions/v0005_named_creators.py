"""Every Journal entry names its creator. That it names its source event is as old as the table."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.execute(
        r"""
        ALTER TABLE journal_entries
            ADD CONSTRAINT names_its_creator CHECK (created_by ~ '\S');
        """
    )
