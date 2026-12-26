"""One Ledger process and database for the whole run; tests keep apart by using new Accounts."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from message_bus import mock_bus
from postgres_cluster import PostgresCluster

from meridian.ledger.cli import main

from .service import LedgerDatabaseUrls, LedgerService


@pytest.fixture(scope="session")
def ledger_database(postgres: PostgresCluster) -> LedgerDatabaseUrls:
    postgres.create_database("ledger")
    urls = LedgerDatabaseUrls(
        owner=postgres.url("postgres", "ledger"), app=postgres.url("ledger_app", "ledger")
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MERIDIAN_LEDGER_OWNER_DATABASE_URL", urls.owner)
        assert main(["migrate"]) == 0
    return urls


@pytest.fixture(scope="session")
def bus() -> Iterator[str]:
    """Not the shared bus: there, each test's gateway starts its Venue fill IDs over."""
    with mock_bus() as address:
        yield address


@pytest.fixture(scope="session")
def ledger(ledger_database: LedgerDatabaseUrls, bus: str) -> Iterator[LedgerService]:
    service = LedgerService(ledger_database, bus)
    service.start()
    yield service
    service.kill()


@pytest.fixture
def account_id() -> UUID:
    return uuid4()
