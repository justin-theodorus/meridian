"""What the services with a Postgres database of their own share (ADR 0002, ADR 0010)."""

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine

ROLE_ESCAPES_ISOLATION = """
SELECT 1 FROM pg_roles r
WHERE r.rolname = current_user AND (
    r.rolsuper OR r.rolbypassrls OR EXISTS (
        SELECT FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p')
          AND pg_has_role(r.oid, c.relowner, 'USAGE')))
"""
"""Returns a row when row-level security does not apply to the connected role."""


def upgrade_to_head(database_url: str, migrations: str) -> None:
    """Apply every pending migration in one transaction, as the role that owns the tables.

    `migrations` names an Alembic script directory, as `package.name:directory`.
    """
    engine = create_engine(
        # A creator, so that all commands accept the same libpq connection strings.
        "postgresql+psycopg://",
        creator=lambda: psycopg.connect(database_url),
        poolclass=NullPool,
    )
    config = Config()
    config.set_main_option("script_location", migrations)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
