"""Infrastructure that the tests of more than one service use."""

import os
from collections.abc import Iterator

import pytest
from confluent_kafka import Producer
from postgres_cluster import PostgresCluster, running_cluster

BROKER_TIMEOUT_SECONDS = 10


@pytest.fixture(scope="session")
def postgres() -> Iterator[PostgresCluster]:
    """One cluster per run; each service's tests make their own databases in it."""
    with running_cluster() as cluster:
        yield cluster


@pytest.fixture(scope="session")
def bus() -> Iterator[str]:
    """The address of a bus: a real one when given, else the Kafka client's built-in mock broker.

    The mock runs in this process but listens on localhost, so other processes can use it too.
    """
    if real := os.environ.get("MERIDIAN_TEST_BUS"):
        yield real
        return
    host = Producer({"bootstrap.servers": "ignored", "test.mock.num.brokers": 1})
    [broker] = host.list_topics(timeout=BROKER_TIMEOUT_SECONDS).brokers.values()
    yield f"{broker.host}:{broker.port}"
    host.close()
