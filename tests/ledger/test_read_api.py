"""The internal read API. What it returns is tested through the gateway, its only caller."""

from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from meridian.ledger.api import create_app

from .service import LedgerDatabaseUrls


@pytest.mark.parametrize("books", ["balances", "positions"])
def test_account_without_entries_has_empty_books(
    books: str, ledger_api: str, account_id: UUID
) -> None:
    response = httpx.get(f"{ledger_api}/accounts/{account_id}/{books}")

    assert (response.status_code, response.json()) == (200, [])


def test_read_api_refuses_a_role_that_escapes_row_level_security(
    ledger_database: LedgerDatabaseUrls,
) -> None:
    with (
        pytest.raises(RuntimeError, match="row-level security"),
        TestClient(create_app(ledger_database.owner)),
    ):
        pass
