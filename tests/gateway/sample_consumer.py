"""A bus consumer that adds up each Account's fees, run as its own process.

python sample_consumer.py <name> <bootstrap servers> <database URL>
"""

import sys

import psycopg

from meridian.bus import (
    CREATE_PROCESSED_EVENTS,
    BusEvent,
    Connection,
    FillEvent,
    IdempotentConsumer,
    Topic,
)


def create_tables(database_url: str) -> None:
    with psycopg.connect(database_url) as connection:
        connection.execute(CREATE_PROCESSED_EVENTS)
        connection.execute(
            "CREATE TABLE fees (account_id uuid PRIMARY KEY, fills int NOT NULL, total numeric)"
        )


def add_fee(connection: Connection, event: BusEvent) -> None:
    if not isinstance(event, FillEvent):
        raise TypeError(f"unexpected event {event}")
    connection.execute(
        """
        INSERT INTO fees VALUES (%s, 1, %s)
        ON CONFLICT (account_id) DO UPDATE SET fills = fees.fills + 1,
            total = fees.total + excluded.total
        """,
        (event.account_id, event.fee),
    )


if __name__ == "__main__":
    name, bootstrap_servers, database_url = sys.argv[1:]
    IdempotentConsumer(
        name,
        [Topic.FILLS],
        add_fee,
        bootstrap_servers=bootstrap_servers,
        database_url=database_url,
    ).run()
