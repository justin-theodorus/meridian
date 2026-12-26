"""The Ledger's consumer of the bus."""

import psycopg

from meridian.bus import IdempotentConsumer, Topic
from meridian.ledger._posting import book_event
from meridian.postgres import ROLE_ESCAPES_ISOLATION

CONSUMER_NAME = "ledger"


def consume_events(database_url: str, bootstrap_servers: str) -> None:
    """Book events until something raises; starting again resumes without double-booking."""
    with psycopg.connect(database_url) as connection:
        if connection.execute(ROLE_ESCAPES_ISOLATION).fetchone() is not None:
            raise RuntimeError(
                "the Ledger's database role bypasses row-level security; use ledger_app"
            )
    IdempotentConsumer(
        CONSUMER_NAME,
        [Topic.FILLS],
        book_event,
        bootstrap_servers=bootstrap_servers,
        database_url=database_url,
    ).run()
