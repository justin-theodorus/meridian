"""Consuming the bus so that a redelivered event has no second effect (EB-2)."""

import logging
from collections.abc import Callable, Sequence

import psycopg
from confluent_kafka import Consumer, KafkaError, KafkaException, TopicPartition
from psycopg.rows import DictRow, dict_row

from meridian.bus.events import BusEvent, Topic, decode_event

POLL_SECONDS = 1.0
# How long the events of a killed consumer wait before another instance may take them over.
SESSION_TIMEOUT_SECONDS = 10

CREATE_PROCESSED_EVENTS = """
CREATE TABLE processed_events (
    consumer text NOT NULL,
    event_id uuid NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, event_id)
)
"""
"""The table each consumer needs in its own database. Its role needs INSERT and SELECT on it."""

type Connection = psycopg.Connection[DictRow]

logger = logging.getLogger(__name__)


class IdempotentConsumer:
    """Applies each event's effects on the consumer's own database exactly once.

    `handle` runs inside the transaction that records the event ID, so the effects it writes through
    the given connection and that record commit together or not at all. The bus is told only
    afterwards, so a crash at any point leads to redelivery, never to a lost event.
    """

    def __init__(
        self,
        name: str,
        topics: Sequence[Topic],
        handle: Callable[[Connection, BusEvent], None],
        *,
        bootstrap_servers: str,
        database_url: str,
    ) -> None:
        """`name` identifies the consumer on the bus and in `processed_events`; never change it."""
        self._name = name
        self._topics = [topic.value for topic in topics]
        self._handle = handle
        self._bootstrap_servers = bootstrap_servers
        self._database_url = database_url

    def run(self) -> None:
        """Consume until something raises, including `handle`; running again resumes safely.

        An invalid event raises too, so it blocks its consumer instead of being skipped.
        """
        consumer = Consumer(
            {
                "bootstrap.servers": self._bootstrap_servers,
                "group.id": self._name,
                "session.timeout.ms": SESSION_TIMEOUT_SECONDS * 1000,
                "enable.auto.commit": False,
                "auto.offset.reset": "earliest",
                "on_commit": _log_failed_commit,
            }
        )
        try:
            consumer.subscribe(self._topics)
            with psycopg.Connection[DictRow].connect(
                self._database_url, autocommit=True, row_factory=dict_row
            ) as connection:
                while True:
                    message = consumer.poll(POLL_SECONDS)
                    if message is None:
                        continue
                    if error := message.error():
                        raise KafkaException(error)
                    self._process(connection, decode_event(message.value() or b""))
                    consumer.commit(message=message)
        finally:
            consumer.close()

    def _process(self, connection: Connection, event: BusEvent) -> None:
        with connection.transaction():
            recorded = connection.execute(
                """
                INSERT INTO processed_events (consumer, event_id) VALUES (%s, %s)
                ON CONFLICT DO NOTHING
                """,
                (self._name, event.event_id),
            )
            if recorded.rowcount == 0:
                logger.info("%s skipped the redelivered event %s", self._name, event.event_id)
                return
            self._handle(connection, event)


def _log_failed_commit(error: KafkaError | None, _: list[TopicPartition]) -> None:
    # Harmless: the events come again and are skipped by their IDs.
    if error is not None:
        logger.warning("Committing offsets failed: %s", error)
