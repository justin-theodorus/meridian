"""Infrastructure that the tests of more than one service use."""

import os
from collections.abc import Iterator

import pytest
from message_bus import mock_bus
from postgres_cluster import PostgresCluster, running_cluster


@pytest.fixture(scope="session")
def postgres() -> Iterator[PostgresCluster]:
    """One cluster per run; each service's tests make their own databases in it."""
    with running_cluster() as cluster:
        yield cluster


@pytest.fixture(scope="session")
def bus() -> Iterator[str]:
    """The address of a bus: a real one when given, else the Kafka client's built-in mock broker."""
    if real := os.environ.get("MERIDIAN_TEST_BUS"):
        yield real
        return
    with mock_bus() as address:
        yield address
