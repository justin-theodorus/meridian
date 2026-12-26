"""The Ledger's consumer of the bus."""

import psycopg

from meridian.bus import IdempotentConsumer, Topic
from meridian.ledger._posting import CONSUMER_NAME, book_event
from meridian.ledger._scope import refuse_role_that_escapes_isolation


def consume_events(database_url: str, bootstrap_servers: str) -> None:
    """Book events until something raises; starting again resumes without double-booking."""
    with psycopg.connect(database_url) as connection:
        refuse_role_that_escapes_isolation(connection)
    IdempotentConsumer(
        CONSUMER_NAME,
        [Topic.FILLS],
        book_event,
        bootstrap_servers=bootstrap_servers,
        database_url=database_url,
    ).run()
