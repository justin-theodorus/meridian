"""Where consumers put events they can never apply, so that the others keep flowing (ADR 0016).

A dead letter has the key, value and headers of the message it was, plus these headers:
`dead-letter-consumer`, `dead-letter-topic`, `dead-letter-partition` and `dead-letter-offset` say
which consumer refused it and where it stood, and `dead-letter-reason` says why. A consumer that
is stopped at the wrong moment adds the same one again, with the same consumer and offset.
"""

import logging
from collections.abc import Sequence

from confluent_kafka import KafkaError, KafkaException, Message, Producer
from prometheus_client import Counter
from pydantic import ValidationError

from meridian.bus.events import Topic

DELIVERY_TIMEOUT_SECONDS = 30.0
MAX_REASON_LENGTH = 500
# The default limit of the bus. A producer's own is lower, which leaves room for the headers.
MAX_MESSAGE_BYTES = 1024 * 1024

DEAD_LETTERS = Counter(
    "meridian_dead_letters",
    "Messages a consumer moved to the dead-letter topic, with repeats after a restart",
    ["consumer", "topic"],
)

logger = logging.getLogger(__name__)


class InvalidEventError(Exception):
    """The event itself is wrong, so that no later try can apply it. The message says why."""


UNUSABLE = (ValidationError, InvalidEventError)
"""What only the event can cause. Anything else, such as a database that is away or a bug, must
stop the consumer instead: it would hit the next events too, and they would all end up here."""


class DeadLetterProducer:
    def __init__(self, consumer: str, topics: Sequence[Topic], bootstrap_servers: str) -> None:
        self._consumer = consumer
        self._producer = Producer(
            {
                "bootstrap.servers": bootstrap_servers,
                "enable.idempotence": True,
                "message.max.bytes": MAX_MESSAGE_BYTES,
            }
        )
        for topic in topics:
            # From zero, because a rate cannot show the first increase of a new series.
            DEAD_LETTERS.labels(consumer, topic.value)

    def add(self, message: Message, error: Exception) -> None:
        """Return once the bus has confirmed the dead letter, or raise."""
        topic = message.topic() or ""
        position = f"{topic} [{message.partition()}] at offset {message.offset()}"
        errors: list[KafkaError] = []

        def on_delivery(failure: KafkaError | None, _: Message) -> None:
            if failure is not None:
                errors.append(failure)

        self._producer.produce(
            Topic.DEAD_LETTERS.value,
            key=message.key(),
            value=message.value(),
            headers=[
                *(message.headers() or []),
                ("dead-letter-consumer", self._consumer),
                ("dead-letter-topic", topic),
                ("dead-letter-partition", str(message.partition())),
                ("dead-letter-offset", str(message.offset())),
                ("dead-letter-reason", _reason(error)),
            ],
            on_delivery=on_delivery,
        )
        unconfirmed = self._producer.flush(DELIVERY_TIMEOUT_SECONDS)
        if errors:
            raise KafkaException(errors[0])
        if unconfirmed:
            raise TimeoutError(f"the bus did not confirm the dead letter from {position}")
        DEAD_LETTERS.labels(self._consumer, topic).inc()
        # Without the reason, which can repeat what the event holds.
        logger.error(
            "%s moved the message on %s to the dead-letter topic: %s",
            self._consumer,
            position,
            type(error).__name__,
        )

    def close(self) -> None:
        # What is unconfirmed will be consumed, and added, again.
        self._producer.purge()
        self._producer.close()


def _reason(error: Exception) -> str:
    if isinstance(error, ValidationError):
        problems = error.errors(include_url=False, include_input=False, include_context=False)
        reason = "; ".join(
            ": ".join(filter(None, (".".join(map(str, each["loc"])), each["msg"])))
            for each in problems
        )
    else:
        reason = str(error)
    return reason[:MAX_REASON_LENGTH]
