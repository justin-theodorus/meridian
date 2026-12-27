"""The combined balances: from the Ledger and a fake ECB to the gateway's public API."""

from collections.abc import Callable, Iterator
from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from ledger.service import LedgerService, grant

from meridian.gateway import GatewaySettings, create_app

from .conftest import GATEWAY_URL, MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_ecb import RATES, FakeEcb, daily_rates, fake_ecb_server
from .trader import Trader

PATH = "/v1/combined-balances"


@pytest.fixture
def ecb() -> Iterator[FakeEcb]:
    with fake_ecb_server() as server:
        yield server


@pytest.fixture
def gateway_settings(
    database: GatewayDatabaseUrls, ledger_api: str, ecb: FakeEcb
) -> GatewaySettings:
    return GatewaySettings(
        database_url=database.app,
        master_key=MASTER_KEY,
        ledger_url=ledger_api,
        ecb_rates_url=ecb.url,
    )


def deposit(client: TestClient, account_id: str, **amounts: str) -> None:
    for asset, amount in amounts.items():
        response = client.post(
            f"/v1/accounts/{account_id}/cash-movements",
            json={"kind": "deposit", "asset": asset, "amount": amount},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 201, response.text


def combined(client: TestClient) -> dict[str, Any]:
    response = client.get(PATH)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def values(body: dict[str, Any]) -> dict[str, str | None]:
    return {row["asset"]: row["value"] for row in body["assets"]}


def test_all_accounts_of_the_user_are_added_up_in_sgd(
    trader: Trader, new_trader: Callable[[str], Trader]
) -> None:
    second = trader.client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
    deposit(trader.client, trader.account_id, SGD="100.5", USD="1000", IDR="5000000")
    deposit(trader.client, second, USD="500", USDT="200")
    stranger = new_trader("stranger")
    deposit(stranger.client, stranger.account_id, SGD="7")

    body = combined(trader.client)

    # 1 USD = 1.3894 / 1.0695 SGD and 1 IDR = 1.3894 / 19709.66 SGD.
    assert body["base_currency"] == "SGD"
    assert body["rate_date"] == "2026-12-24"
    assert body["assets"] == [
        {
            "asset": "IDR",
            "holding": "5000000",
            "assumed_equal_to": None,
            "rate": "0.0000704933519909",
            "value": "352.47",
        },
        {
            "asset": "SGD",
            "holding": "100.5",
            "assumed_equal_to": None,
            "rate": "1",
            "value": "100.5",
        },
        {
            "asset": "USD",
            "holding": "1500",
            "assumed_equal_to": None,
            "rate": "1.29911173446",
            "value": "1948.67",
        },
        {
            "asset": "USDT",
            "holding": "200",
            "assumed_equal_to": "USD",
            "rate": "1.29911173446",
            "value": "259.82",
        },
    ]
    assert body["total"] == "2661.46"
    assert combined(stranger.client)["total"] == "7"


def test_an_asset_without_a_rate_is_listed_but_not_in_the_total(
    trader: Trader, ledger: LedgerService
) -> None:
    ledger.book([grant(UUID(trader.account_id), BTC="1.5", SGD="10", ETH="0")])

    body = combined(trader.client)

    assert body["total"] == "10"
    assert values(body)["BTC"] is None
    assert next(row["asset"] for row in body["assets"]) == "SGD"


def test_a_currency_that_the_ecb_leaves_out_has_no_rate(trader: Trader, ecb: FakeEcb) -> None:
    ecb.body = daily_rates({name: rate for name, rate in RATES.items() if name != "USD"})
    deposit(trader.client, trader.account_id, SGD="10", USD="10", USDT="10")

    body = combined(trader.client)

    assert body["total"] == "10"
    assert values(body) == {"SGD": "10", "USD": None, "USDT": None}


def test_without_any_rates_the_holdings_are_shown_without_a_total(
    trader: Trader, ecb: FakeEcb
) -> None:
    ecb.status = 503
    deposit(trader.client, trader.account_id, SGD="10")

    body = combined(trader.client)

    assert (body["total"], body["rate_date"], body["are_rates_old"]) == (None, None, False)
    [row] = body["assets"]
    assert (row["holding"], row["rate"], row["value"]) == ("10", None, None)


@pytest.mark.parametrize(("age_days", "is_old"), [(3, False), (10, True)])
def test_old_rates_are_used_and_marked_as_old(
    age_days: int, is_old: bool, trader: Trader, ecb: FakeEcb
) -> None:
    rate_date = (date.today() - timedelta(days=age_days)).isoformat()
    ecb.body = daily_rates(rate_date=rate_date)
    deposit(trader.client, trader.account_id, SGD="10")

    body = combined(trader.client)

    assert (body["total"], body["rate_date"]) == ("10", rate_date)
    assert body["are_rates_old"] is is_old


def test_conversion_creates_no_journal_entries(trader: Trader, ledger: LedgerService) -> None:
    deposit(trader.client, trader.account_id, USD="1000", USDT="10")

    def books() -> list[list[tuple[Any, ...]]]:
        return [ledger.query(f"SELECT * FROM {table}") for table in ("journal_entries", "postings")]

    before = books()
    assert combined(trader.client)["total"] is not None

    assert books() == before
    assert ledger.entry_count(UUID(trader.account_id)) == 2


def test_long_holdings_do_not_break_the_total(trader: Trader, ledger: LedgerService) -> None:
    ledger.book([grant(UUID(trader.account_id), USD="9999999999.99999999", SGD="0.01")])

    # 9999999999.99999999 * 1.3894 / 1.0695 + 0.01
    assert combined(trader.client)["total"] == "12991117344.56"


def test_a_user_without_accounts_has_a_total_of_zero(
    signed_in: Callable[[str], TestClient],
) -> None:
    body = combined(signed_in("newcomer"))

    assert (body["total"], body["assets"]) == ("0", [])


def test_only_a_signed_in_user_gets_combined_balances(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    keys = f"/v1/accounts/{trader.account_id}/api-keys"
    secret = trader.client.post(keys).json()["secret"]
    anonymous = new_client()

    assert anonymous.get(PATH).status_code == 401
    as_bot = anonymous.get(PATH, headers={"Authorization": f"Bearer {secret}"})
    assert as_bot.status_code == 403


def test_ledger_that_does_not_answer_is_reported_as_unavailable(
    trader: Trader, database: GatewayDatabaseUrls, ecb: FakeEcb
) -> None:
    settings = GatewaySettings(
        database_url=database.app,
        master_key=MASTER_KEY,
        ledger_url="http://127.0.0.1:1",
        ecb_rates_url=ecb.url,
    )
    with TestClient(create_app(settings), base_url=GATEWAY_URL) as client:
        client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
        response = client.get(PATH)

    assert response.status_code == 503
    assert response.json() == {"detail": "The Ledger is not answering; try again later"}
