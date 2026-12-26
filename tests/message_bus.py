from collections.abc import Iterator
from contextlib import contextmanager

from confluent_kafka import Producer

BROKER_TIMEOUT_SECONDS = 10


@contextmanager
def mock_bus() -> Iterator[str]:
    """The address of the Kafka client's mock broker.

    It runs in this process but listens on localhost, so other processes can use it too.
    """
    host = Producer({"bootstrap.servers": "ignored", "test.mock.num.brokers": 1})
    [broker] = host.list_topics(timeout=BROKER_TIMEOUT_SECONDS).brokers.values()
    yield f"{broker.host}:{broker.port}"
    host.close()
