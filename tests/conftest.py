"""Infrastructure that the tests of more than one service use."""

import os
from collections.abc import Iterator

import pytest
from ledger.service import LedgerDatabaseUrls, LedgerService
from message_bus import mock_bus
from postgres_cluster import PostgresCluster, running_cluster
from web_server import serving

from meridian.ledger.api import create_app as create_ledger_api
from meridian.ledger.cli import main as ledger_cli


@pytest.fixture(autouse=True)
def no_gateway_from_outside(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Backtest in a test must not be registered with the gateway of whoever runs the tests."""
    monkeypatch.delenv("MERIDIAN_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MERIDIAN_API_KEY", raising=False)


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


@pytest.fixture(scope="session")
def ledger_database(postgres: PostgresCluster) -> LedgerDatabaseUrls:
    postgres.create_database("ledger")
    urls = LedgerDatabaseUrls(
        owner=postgres.url("postgres", "ledger"), app=postgres.url("ledger_app", "ledger")
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MERIDIAN_LEDGER_OWNER_DATABASE_URL", urls.owner)
        assert ledger_cli(["migrate"]) == 0
    return urls


@pytest.fixture(scope="session")
def ledger(ledger_database: LedgerDatabaseUrls) -> Iterator[LedgerService]:
    """One Ledger process and database for the whole run; tests keep apart by using new Accounts."""
    # Not the shared bus: there, each test's gateway starts its Venue fill IDs over.
    with mock_bus() as address:
        service = LedgerService(ledger_database, address)
        service.start()
        yield service
        service.kill()


@pytest.fixture(scope="session")
def ledger_api(ledger_database: LedgerDatabaseUrls) -> Iterator[str]:
    """The address of the read API over the books of `ledger`."""
    with serving(create_ledger_api(ledger_database.app)) as url:
        yield url
