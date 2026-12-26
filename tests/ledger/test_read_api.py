"""The internal read API. What it returns is tested through the gateway, its only caller."""

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.ledger.api import create_app

from .service import LedgerDatabaseUrls

# More than the server has threads.
BURST = 120


@pytest.mark.parametrize("books", ["balances", "positions"])
def test_account_without_entries_has_empty_books(
    books: str, ledger_api: str, account_id: UUID
) -> None:
    response = httpx.get(f"{ledger_api}/accounts/{account_id}/{books}")

    assert (response.status_code, response.json()) == (200, [])


def test_burst_of_reads_is_answered(ledger_api: str, account_id: UUID) -> None:
    with (
        httpx.Client(limits=httpx.Limits(max_connections=BURST)) as client,
        ThreadPoolExecutor(BURST) as readers,
    ):
        answers = readers.map(
            lambda _: client.get(f"{ledger_api}/accounts/{account_id}/balances").status_code,
            range(BURST),
        )

        assert set(answers) == {200}


def test_read_api_cannot_write_to_the_books(ledger_database: LedgerDatabaseUrls) -> None:
    app = create_app(ledger_database.app)

    with (
        TestClient(app),
        app.state.pool.connection() as connection,
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
    ):
        connection.execute("UPDATE positions SET quantity = 0")


def test_read_api_refuses_a_role_that_escapes_row_level_security(
    ledger_database: LedgerDatabaseUrls,
) -> None:
    with (
        pytest.raises(RuntimeError, match="row-level security"),
        TestClient(create_app(ledger_database.owner)),
    ):
        pass
