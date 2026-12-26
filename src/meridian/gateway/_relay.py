"""Publishes outbox rows to the bus, at least once and in order per Account."""

import logging
import time
from dataclasses import dataclass
from functools import partial

import psycopg
from confluent_kafka import KafkaError, KafkaException, Message, Producer
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from psycopg.rows import class_row

from meridian.bus import TRACEPARENT_HEADER
from meridian.gateway._metrics import PUBLISH_DELAY, RELAY_FAILURES
from meridian.telemetry import start_span, traceparent_of

BATCH_SIZE = 500
IDLE_SECONDS = 0.1
RETRY_SECONDS = 1.0
DELIVERY_TIMEOUT_SECONDS = 30.0

# Any constant will do: it only has to be the same in every relay.
_RELAY_LOCK = 31

logger = logging.getLogger(__name__)


class PublishError(Exception):
    """The bus did not confirm every event of a batch."""


@dataclass(frozen=True, slots=True)
class _Row:
    position: int
    topic: str
    account_id: str
    payload: str
    traceparent: str | None


def relay_outbox(database_url: str, bootstrap_servers: str) -> None:
    """Publish outbox rows until interrupted, waiting out database and bus outages.

    Safe to kill at any point: a row is marked published only once the bus has confirmed it, so
    whatever was in flight is published again with the same event ID.
    """
    while True:
        try:
            _relay_until_failure(database_url, bootstrap_servers)
        except (psycopg.OperationalError, KafkaException, PublishError):
            RELAY_FAILURES.inc()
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
        cursor = connection.cursor(row_factory=class_row(_Row))
        rows = cursor.execute(
            """
            SELECT position, topic, account_id::text, payload, traceparent FROM outbox
            WHERE published_at IS NULL ORDER BY position LIMIT %s
            """,
            (BATCH_SIZE,),
        ).fetchall()
        if not rows:
            return 0
        _publish(producer, rows)
        delays = connection.execute(
            """
            UPDATE outbox SET published_at = now() WHERE position = ANY(%s)
            RETURNING topic, extract(epoch FROM clock_timestamp() - created_at)::float8
            """,
            ([row.position for row in rows],),
        ).fetchall()
    for topic, seconds in delays:
        PUBLISH_DELAY.labels(topic).observe(seconds)
    return len(rows)


def _publish(producer: Producer, rows: list[_Row]) -> None:
    """Return once the bus has confirmed every row's event."""
    errors: list[KafkaError] = []

    def on_delivery(publishing: Span, error: KafkaError | None, _: Message) -> None:
        if error is not None:
            errors.append(error)
            publishing.set_status(Status(StatusCode.ERROR, error.name()))
        publishing.end()

    for row in rows:
        publishing = start_span(
            f"publish {row.topic}",
            kind=SpanKind.PRODUCER,
            parent=row.traceparent,
            attributes={
                "messaging.system": "kafka",
                "messaging.destination.name": row.topic,
                "meridian.account_id": row.account_id,
            },
        )
        traceparent = traceparent_of(publishing)
        producer.produce(
            row.topic,
            key=row.account_id,
            value=row.payload,
            headers=None if traceparent is None else {TRACEPARENT_HEADER: traceparent},
            on_delivery=partial(on_delivery, publishing),
        )
    unconfirmed = producer.flush(DELIVERY_TIMEOUT_SECONDS)
    if errors or unconfirmed:
        raise PublishError(f"{len(errors)} events failed {errors[:1]}, {unconfirmed} unconfirmed")
