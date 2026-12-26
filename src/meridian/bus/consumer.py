"""Consuming the bus so that a redelivered event has no second effect (EB-2)."""

import logging
import time
from collections.abc import Callable, Sequence

import psycopg
from confluent_kafka import Consumer, KafkaError, KafkaException, Message, TopicPartition
from opentelemetry.trace import SpanKind
from prometheus_client import Histogram
from psycopg.rows import DictRow, dict_row

from meridian.bus.dead_letters import UNUSABLE, DeadLetterProducer
from meridian.bus.events import BusEvent, Topic, decode_event
from meridian.telemetry import span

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

TRACEPARENT_HEADER = "traceparent"
"""The message header that carries the trace an event belongs to."""

PROCESSING_DURATION = Histogram(
    "meridian_event_processing_seconds",
    "Time to apply one delivery of an event, up to the commit",
    ["consumer", "event_type", "outcome"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 5),
)

type Connection = psycopg.Connection[DictRow]

logger = logging.getLogger(__name__)


class IdempotentConsumer:
    """Applies each event's effects on the consumer's own database exactly once.

    `handle` runs inside the transaction that records the event ID, so the effects it writes through
    the given connection and that record commit together or not at all. The bus is told only
    afterwards, so a crash at any point leads to redelivery, never to a lost event.

    A message that is no valid event, or that `handle` refuses with `InvalidEventError`, goes to the
    dead-letter topic with none of its effects, and later events are applied without it.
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
        self._topics = topics
        self._handle = handle
        self._bootstrap_servers = bootstrap_servers
        self._database_url = database_url

    def run(self) -> None:
        """Consume until anything but an unusable event raises; running again resumes safely."""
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
        dead_letters = DeadLetterProducer(self._name, self._topics, self._bootstrap_servers)
        try:
            consumer.subscribe([topic.value for topic in self._topics])
            with psycopg.Connection[DictRow].connect(
                self._database_url, autocommit=True, row_factory=dict_row
            ) as connection:
                while True:
                    message = consumer.poll(POLL_SECONDS)
                    if message is None:
                        continue
                    if error := message.error():
                        raise KafkaException(error)
                    try:
                        self._receive(connection, message)
                    except UNUSABLE as refusal:
                        dead_letters.add(message, refusal)
                    consumer.commit(message=message)
        finally:
            dead_letters.close()
            consumer.close()

    def _receive(self, connection: Connection, message: Message) -> None:
        event = decode_event(message.value() or b"")
        started = time.perf_counter()
        with span(
            f"process {event.event_type}",
            kind=SpanKind.CONSUMER,
            parent=_traceparent(message),
            attributes={
                "messaging.system": "kafka",
                "messaging.destination.name": message.topic() or "",
                "messaging.consumer.group.name": self._name,
                "meridian.event_id": str(event.event_id),
                "meridian.account_id": str(event.account_id),
            },
        ) as processing:
            outcome = "applied" if self._process(connection, event) else "repeated"
            processing.set_attribute("meridian.outcome", outcome)
        PROCESSING_DURATION.labels(self._name, event.event_type, outcome).observe(
            time.perf_counter() - started
        )

    def _process(self, connection: Connection, event: BusEvent) -> bool:
        """Apply the event, or return False if an earlier delivery was applied."""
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
                return False
            self._handle(connection, event)
        return True


def _traceparent(message: Message) -> str | None:
    value = dict(message.headers() or []).get(TRACEPARENT_HEADER)
    return value.decode("ascii", errors="replace") if isinstance(value, bytes) else None


def _log_failed_commit(error: KafkaError | None, _: list[TopicPartition]) -> None:
    # Harmless: the events come again and are skipped by their IDs.
    if error is not None:
        logger.warning("Committing offsets failed: %s", error)
