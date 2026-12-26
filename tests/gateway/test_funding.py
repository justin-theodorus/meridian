"""Cash movements and FX conversions through the gateway's public API."""

from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from ledger.service import LedgerService

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway._rate_limit import SubmitLimiter
from meridian.gateway.venue import VenueCredentials

from .binance_trading import create_account
from .conftest import GATEWAY_URL, MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, FakeBinance
from .trader import Trader

DEPOSIT = {"kind": "deposit", "asset": "SGD", "amount": "100.5"}
CONVERSION = {"from_asset": "SGD", "from_amount": "100", "to_asset": "USD", "rate": "0.75"}
BOTH = pytest.mark.parametrize(
    ("what", "body"), [("cash-movements", DEPOSIT), ("fx-conversions", CONVERSION)]
)


@pytest.fixture
def gateway_settings(database: GatewayDatabaseUrls, ledger_api: str) -> GatewaySettings:
    return GatewaySettings(database_url=database.app, master_key=MASTER_KEY, ledger_url=ledger_api)


def post(
    client: TestClient, account_id: str, what: str, body: dict[str, Any], key: str | None = None
) -> Response:
    return client.post(
        f"/v1/accounts/{account_id}/{what}",
        json=body,
        headers={"Idempotency-Key": key or str(uuid4())},
    )


def move(trader: Trader, key: str | None = None, **changes: Any) -> Response:
    return post(trader.client, trader.account_id, "cash-movements", DEPOSIT | changes, key)


def convert(trader: Trader, key: str | None = None, **changes: Any) -> Response:
    return post(trader.client, trader.account_id, "fx-conversions", CONVERSION | changes, key)


def holdings(trader: Trader) -> dict[str, str]:
    response = trader.client.get(f"/v1/accounts/{trader.account_id}/balances")
    assert response.status_code == 200, response.text
    return {row["asset"]: row["holding"] for row in response.json()}


def test_deposits_and_withdrawals_change_the_balances(trader: Trader) -> None:
    deposited = move(trader)
    withdrawn = move(trader, kind="withdrawal", amount="0.50")

    assert (deposited.status_code, withdrawn.status_code) == (201, 201)
    answer = withdrawn.json()
    assert UUID(answer.pop("id"))
    assert answer.pop("recorded_at").endswith("Z")
    assert answer == {"kind": "withdrawal", "asset": "SGD", "amount": "0.5"}
    assert holdings(trader) == {"SGD": "100"}


def test_conversion_changes_one_asset_into_another_at_the_users_rate(trader: Trader) -> None:
    move(trader, asset="IDR", amount="120000000")

    converted = convert(
        trader, from_asset="IDR", from_amount="60000000", rate="0.000083333333333333"
    )

    assert converted.status_code == 201, converted.text
    answer = converted.json()
    assert UUID(answer.pop("id"))
    assert answer.pop("recorded_at").endswith("Z")
    assert answer == {
        "from_asset": "IDR",
        "from_amount": "60000000",
        "to_asset": "USD",
        "to_amount": "4999.99999999998",
        "rate": "0.000083333333333333",
    }
    assert holdings(trader) == {"IDR": "60000000", "USD": "4999.99999999998"}


def test_more_than_the_balance_is_refused(trader: Trader, ledger: LedgerService) -> None:
    move(trader)

    refusals = [
        move(trader, kind="withdrawal", amount="100.50000001"),
        convert(trader, from_amount="100.50000001"),
        move(trader, kind="withdrawal", asset="USD", amount="1"),
    ]

    assert [each.status_code for each in refusals] == [409] * 3
    assert refusals[0].json() == {
        "detail": "The Account holds 100.5 SGD, which is less than 100.50000001"
    }
    assert ledger.entry_count(UUID(trader.account_id)) == 1
    assert move(trader, kind="withdrawal").status_code == 201


def test_repeated_key_gets_the_original_answer_and_books_nothing_more(trader: Trader) -> None:
    deposited, converted = move(trader, "deposit"), convert(trader, "convert")
    move(trader, kind="withdrawal", amount="0.5")

    # The conversion would no longer be covered, but it is not made again.
    for repeated, original in [
        (move(trader, "deposit", amount="100.50"), deposited),
        (convert(trader, "convert"), converted),
    ]:
        assert (repeated.status_code, repeated.text) == (201, original.text)
    assert holdings(trader) == {"SGD": "0", "USD": "75"}


def test_repeated_key_with_another_request_is_refused(trader: Trader) -> None:
    assert move(trader, "key").status_code == 201
    assert convert(trader, "other-key", from_amount="1").status_code == 201

    refusals = [
        move(trader, "key", amount="100"),
        move(trader, "key", asset="USD"),
        move(trader, "key", kind="withdrawal"),
        convert(trader, "key"),
        convert(trader, "other-key", from_amount="1", rate="0.7"),
        move(trader, "other-key"),
    ]

    assert [each.status_code for each in refusals] == [409] * len(refusals)
    assert refusals[0].json() == {"detail": "This Idempotency key was used with a different body"}
    assert holdings(trader) == {"SGD": "99.5", "USD": "0.75"}


def test_refused_request_leaves_its_key_unused(trader: Trader) -> None:
    assert move(trader, "key", kind="withdrawal").status_code == 409
    move(trader)

    assert move(trader, "key", kind="withdrawal").status_code == 201


def test_accounts_may_use_the_same_key(new_trader: Callable[[str], Trader]) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")

    assert move(alice, "key").status_code == move(bob, "key", amount="1").status_code == 201
    assert (holdings(alice), holdings(bob)) == ({"SGD": "100.5"}, {"SGD": "1"})


def test_records_of_an_account_are_rate_limited(
    new_trader: Callable[[str], Trader], monkeypatch: pytest.MonkeyPatch
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    app = alice.client.app
    assert isinstance(app, FastAPI)
    monkeypatch.setattr(app.state, "funding_limiter", SubmitLimiter(2, 60))

    assert move(alice).status_code == convert(alice).status_code == 201
    refusals = [move(alice), convert(alice)]

    assert [each.status_code for each in refusals] == [429, 429]
    assert int(refusals[0].headers["Retry-After"]) > 0
    assert holdings(alice) == {"SGD": "0.5", "USD": "75"}
    assert move(bob).status_code == 201


@BOTH
def test_binance_routed_account_is_refused(
    what: str,
    body: dict[str, str],
    signed_in: Callable[[str], TestClient],
    fake_binance: FakeBinance,
    ledger: LedgerService,
) -> None:
    fake_binance.hold(USDT="100")
    client = signed_in("justin")
    account_id = create_account(client, VenueCredentials(API_KEY, API_SECRET))

    response = post(client, account_id, what, body)

    assert response.status_code == 409
    assert "Simulator-routed" in response.json()["detail"]
    assert ledger.entry_count(UUID(account_id)) == 0


@BOTH
def test_only_the_accounts_signed_in_owner_may_record(
    what: str,
    body: dict[str, str],
    new_trader: Callable[[str], Trader],
    new_client: Callable[[], TestClient],
    ledger: LedgerService,
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    key = alice.client.post(f"/v1/accounts/{alice.account_id}/api-keys").json()["secret"]
    bot = new_client()
    bot.headers["Authorization"] = f"Bearer {key}"

    assert post(bot, alice.account_id, what, body).status_code == 403
    assert post(bob.client, alice.account_id, what, body).status_code == 404
    assert post(new_client(), alice.account_id, what, body).status_code == 401
    assert ledger.entry_count(UUID(alice.account_id)) == 0


def test_entry_names_the_user_who_recorded_it(
    trader: Trader, ledger: LedgerService, database: GatewayDatabaseUrls
) -> None:
    move(trader)

    [(created_by,)] = ledger.query(
        "SELECT created_by FROM journal_entries WHERE owner_account_id = %s",
        UUID(trader.account_id),
    )
    kind, _, user_id = created_by.partition(":")
    assert kind == "user"
    assert UUID(user_id)


@pytest.mark.parametrize(
    ("what", "body"),
    [
        ("cash-movements", DEPOSIT | {"amount": "0"}),
        ("cash-movements", DEPOSIT | {"amount": "-1"}),
        ("cash-movements", DEPOSIT | {"amount": 100.5}),
        ("cash-movements", DEPOSIT | {"amount": "0.000000001"}),
        ("cash-movements", DEPOSIT | {"asset": "USTD"}),
        ("cash-movements", DEPOSIT | {"kind": "transfer"}),
        ("cash-movements", DEPOSIT | {"note": "salary"}),
        ("fx-conversions", CONVERSION | {"rate": "0"}),
        ("fx-conversions", CONVERSION | {"rate": 0.75}),
        ("fx-conversions", CONVERSION | {"rate": "0." + "1" * 19}),
        ("fx-conversions", CONVERSION | {"from_amount": "0"}),
        ("fx-conversions", CONVERSION | {"to_asset": "SGD"}),
        ("fx-conversions", CONVERSION | {"to_amount": "75"}),
    ],
)
def test_invalid_request_is_refused(what: str, body: dict[str, Any], trader: Trader) -> None:
    assert post(trader.client, trader.account_id, what, body).status_code == 422


@BOTH
def test_idempotency_key_is_required(what: str, body: dict[str, str], trader: Trader) -> None:
    response = trader.client.post(f"/v1/accounts/{trader.account_id}/{what}", json=body)

    assert response.status_code == 422


@pytest.fixture
def without_ledger(database: GatewayDatabaseUrls) -> Iterator[TestClient]:
    settings = GatewaySettings(
        database_url=database.app, master_key=MASTER_KEY, ledger_url="http://127.0.0.1:1"
    )
    with TestClient(create_app(settings), base_url=GATEWAY_URL) as client:
        yield client


@BOTH
def test_ledger_that_does_not_answer_is_reported_as_unavailable(
    what: str, body: dict[str, str], trader: Trader, without_ledger: TestClient
) -> None:
    without_ledger.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})

    assert post(without_ledger, trader.account_id, what, body).status_code == 503
