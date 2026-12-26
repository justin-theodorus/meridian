"""Publishes outbox rows to the bus, at least once and in order per Account."""

import logging
import time

import psycopg
from confluent_kafka import KafkaError, KafkaException, Message, Producer

BATCH_SIZE = 500
IDLE_SECONDS = 0.1
RETRY_SECONDS = 1.0
DELIVERY_TIMEOUT_SECONDS = 30.0

# Any constant will do: it only has to be the same in every relay.
_RELAY_LOCK = 31

logger = logging.getLogger(__name__)


class PublishError(Exception):
    """The bus did not confirm every event of a batch."""


def relay_outbox(database_url: str, bootstrap_servers: str) -> None:
    """Publish outbox rows until interrupted, waiting out database and bus outages.

    Safe to kill at any point: a row is marked published only once the bus has confirmed it, so
    whatever was in flight is published again with the same event ID.
    """
    while True:
        try:
            _relay_until_failure(database_url, bootstrap_servers)
        except (psycopg.OperationalError, KafkaException, PublishError):
            logger.exception("The outbox relay lost its database or the bus; reconnecting")
            time.sleep(RETRY_SECONDS)


def _relay_until_failure(database_url: str, bootstrap_servers: str) -> None:
    producer = Producer(
        {
            "bootstrap.servers": bootstrap_servers,
            "enable.idempotence": True,
            # Never give up on one message alone: a later one of the same Account could overtake it.
            "message.timeout.ms": 0,
        }
    )
    try:
        with psycopg.connect(database_url, autocommit=True) as connection:
            logger.info("Relaying the outbox to %s", bootstrap_servers)
            while True:
                if _publish_batch(connection, producer) < BATCH_SIZE:
                    time.sleep(IDLE_SECONDS)
    finally:
        # Unconfirmed messages will be read from the outbox again.
        producer.purge()
        producer.close()


def _publish_batch(connection: psycopg.Connection, producer: Producer) -> int:
    with connection.transaction():
        # One relay at a time, or a slower one could publish an Account's events out of order.
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (_RELAY_LOCK,))
        rows = connection.execute(
            """
            SELECT position, topic, account_id::text, payload FROM outbox
            WHERE published_at IS NULL ORDER BY position LIMIT %s
            """,
            (BATCH_SIZE,),
        ).fetchall()
        if not rows:
            return 0
        _publish(producer, [(topic, account_id, payload) for _, topic, account_id, payload in rows])
        connection.execute(
            "UPDATE outbox SET published_at = now() WHERE position = ANY(%s)",
            ([position for position, *_ in rows],),
        )
    return len(rows)


def _publish(producer: Producer, messages: list[tuple[str, str, str]]) -> None:
    """Return once the bus has confirmed every (topic, key, value)."""
    errors: list[KafkaError] = []

    def on_delivery(error: KafkaError | None, _: Message) -> None:
        if error is not None:
            errors.append(error)

    for topic, key, value in messages:
        producer.produce(topic, key=key, value=value, on_delivery=on_delivery)
    unconfirmed = producer.flush(DELIVERY_TIMEOUT_SECONDS)
    if errors or unconfirmed:
        raise PublishError(f"{len(errors)} events failed {errors[:1]}, {unconfirmed} unconfirmed")
