"""Schema migrations of the gateway database, written as plain SQL and run by Alembic."""

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine


def upgrade_to_head(database_url: str) -> None:
    """Apply every pending migration in one transaction, as the role that owns the tables."""
    engine = create_engine(
        # A creator, so that all commands accept the same libpq connection strings.
        "postgresql+psycopg://",
        creator=lambda: psycopg.connect(database_url),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", "meridian.gateway:migrations")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
