"""Accounts routed to the Binance testnet, against a fake of its account endpoint."""

import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.gateway._vault import CredentialVault
from meridian.gateway.venue import VenueCredentials

from .conftest import MASTER_KEY, GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, BINANCE_ACCOUNT, FakeBinance
from .saved_events import outbox


@pytest.fixture
def client(signed_in: Callable[[str], TestClient]) -> TestClient:
    return signed_in("justin")


def rows(database: GatewayDatabaseUrls, query: str) -> list[dict[str, Any]]:
    with psycopg.connect(database.owner, row_factory=psycopg.rows.dict_row) as connection:
        return connection.execute(query.encode()).fetchall()


def with_credentials(**changes: str) -> dict[str, Any]:
    credentials = {"api_key": API_KEY, "api_secret": API_SECRET, **changes}
    return {"venue": "binance_testnet", "venue_credentials": credentials}


def test_account_is_created_with_credentials_the_testnet_accepts(client: TestClient) -> None:
    created = client.post("/v1/accounts", json=BINANCE_ACCOUNT)

    assert created.status_code == 201, created.text
    assert created.json().keys() == {"id", "venue", "created_at"}
    assert created.json()["venue"] == "binance_testnet"
    assert client.get("/v1/accounts").json() == [created.json()]


@pytest.mark.parametrize("wrong", [{"api_key": "a" * 64}, {"api_secret": "a" * 64}])
def test_credentials_the_testnet_refuses_create_nothing(
    wrong: dict[str, str], client: TestClient, database: GatewayDatabaseUrls
) -> None:
    refused = client.post("/v1/accounts", json=with_credentials(**wrong))

    assert refused.status_code == 422
    assert refused.json() == {"detail": "The Venue refused these credentials"}
    assert client.get("/v1/accounts").json() == []
    assert rows(database, "SELECT * FROM venue_grants") == []


@pytest.mark.parametrize(
    "answer",
    [
        (503, b"<html>maintenance</html>"),
        (429, b'{"code": -1003, "msg": "Too many requests queued."}'),
        (400, b'{"code": -1021, "msg": "Timestamp is outside of the recvWindow."}'),
        (302, b""),
        (400, b"[]"),
        (200, b"not json"),
        (200, b'{"uid": 1, "balances": [{"asset": "BTC", "free": "NaN", "locked": "0"}]}'),
        (200, b'{"balances": [{"asset": "BTC", "free": "1", "locked": "0"}]}'),
    ],
)
def test_testnet_trouble_is_not_blamed_on_the_credentials(
    answer: tuple[int, bytes], client: TestClient, fake_binance: FakeBinance
) -> None:
    fake_binance.next_answer = answer

    failed = client.post("/v1/accounts", json=BINANCE_ACCOUNT)

    assert failed.status_code == 503
    assert client.get("/v1/accounts").json() == []
    assert client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 201


@pytest.mark.parametrize("code", [-1022, -2008, -2014, -2015])
def test_every_error_about_the_key_blames_the_credentials(
    code: int, client: TestClient, fake_binance: FakeBinance
) -> None:
    fake_binance.next_answer = (401, b'{"code": %d, "msg": "Refused."}' % code)

    assert client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 422


def test_unreachable_testnet_is_reported(client: TestClient, fake_binance: FakeBinance) -> None:
    fake_binance.shutdown()
    fake_binance.server_close()

    assert client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 503


@pytest.mark.parametrize(
    "body",
    [
        {"venue": "binance_testnet"},
        {"venue": "simulator", "venue_credentials": BINANCE_ACCOUNT["venue_credentials"]},
        {"venue": "binance_testnet", "venue_credentials": {"api_key": API_KEY}},
        with_credentials(api_secret=""),
        with_credentials(api_key=f"{API_KEY}\r\nHost: elsewhere"),
        with_credentials(api_secret="\u00e9" * 64),
        with_credentials(api_secret="a" * 257),
        with_credentials(**{API_SECRET: "a secret pasted as a field name"}),
    ],
)
def test_credentials_must_fit_the_venue_and_are_not_echoed(
    body: dict[str, Any], client: TestClient, fake_binance: FakeBinance
) -> None:
    refused = client.post("/v1/accounts", json=body)

    assert refused.status_code == 422
    assert API_KEY not in refused.text
    assert API_SECRET not in refused.text
    assert fake_binance.requests == 0


def test_credentials_are_encrypted_at_rest(
    client: TestClient, database: GatewayDatabaseUrls
) -> None:
    account_id = client.post("/v1/accounts", json=BINANCE_ACCOUNT).json()["id"]

    [row] = rows(database, "SELECT venue_credentials_encrypted FROM accounts")
    stored = row["venue_credentials_encrypted"]
    everything = "".join(
        str(rows(database, f"SELECT t::text FROM {table} t")) for table in all_tables(database)
    )

    for secret in (API_KEY, API_SECRET):
        assert secret.encode() not in stored
        assert secret not in everything
        assert secret.encode().hex() not in everything
    assert CredentialVault(MASTER_KEY).unseal(UUID(account_id), stored) == VenueCredentials(
        api_key=API_KEY, api_secret=API_SECRET
    )


def all_tables(database: GatewayDatabaseUrls) -> list[str]:
    query = "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
    return [row["tablename"] for row in rows(database, query)]


def test_credentials_are_absent_from_every_response_and_log_line(
    client: TestClient, fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        created = client.post("/v1/accounts", json=BINANCE_ACCOUNT)
        account = f"/v1/accounts/{created.json()['id']}"
        responses = [
            created,
            client.get("/v1/accounts"),
            client.get(account),
            client.get(f"{account}/api-keys"),
            client.get(f"{account}/orders"),
            client.post("/v1/accounts", json=with_credentials(api_key="a" * 64)),
            client.post("/v1/accounts", json=with_credentials(api_secret="a" * 64)),
            client.post("/v1/accounts", json=BINANCE_ACCOUNT | {"extra": 1}),
        ]
        fake_binance.next_answer = (500, f"{API_KEY} {API_SECRET}".encode())
        responses.append(client.post("/v1/accounts", json=BINANCE_ACCOUNT))

    assert [response.status_code for response in responses] == [201, 200, 200, 200, 200] + [
        422
    ] * 3 + [503]
    for secret in (API_KEY, API_SECRET):
        assert secret not in caplog.text
        for response in responses:
            assert secret not in response.text + str(response.headers)


def test_opening_grant_holds_every_asset_free_and_locked(
    client: TestClient, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    fake_binance.balances.append({"asset": "ETH", "free": "0.00000000", "locked": "0.00000000"})

    account_id = client.post("/v1/accounts", json=BINANCE_ACCOUNT).json()["id"]

    [grant] = rows(database, "SELECT account_id::text, balances FROM venue_grants")
    assert grant == {
        "account_id": account_id,
        "balances": {"BTC": "1.00000000", "USDT": "10000.00000000"},
    }


def test_zero_balance_that_the_testnet_reports_is_not_in_the_opening_grant(
    client: TestClient, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    # Scripted, because the fake leaves zero balances out when asked to.
    fake_binance.next_answer = (
        200,
        b'{"uid": 1, "balances": [{"asset": "BTC", "free": "1", "locked": "0"},'
        b' {"asset": "SGD", "free": "0.00", "locked": "0.00"}]}',
    )

    assert client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 201

    [event] = outbox(database, "fills")
    assert (event["event_type"], event["balances"]) == ("venue_granted", {"BTC": "1"})


def test_simulator_account_has_no_grant(client: TestClient, database: GatewayDatabaseUrls) -> None:
    assert client.post("/v1/accounts", json={"venue": "simulator"}).status_code == 201

    assert rows(database, "SELECT * FROM venue_grants") == []


def test_venue_cannot_be_changed_after_creation(
    client: TestClient, database: GatewayDatabaseUrls
) -> None:
    created = client.post("/v1/accounts", json=BINANCE_ACCOUNT).json()
    account = f"/v1/accounts/{created['id']}"

    changes = [
        client.request(method, account, json={"venue": "simulator"})
        for method in ("PATCH", "PUT", "POST")
    ]

    assert [response.status_code for response in changes] == [405] * 3
    assert client.get(account).json() == created
    with psycopg.connect(database.app) as connection:
        connection.execute("SELECT set_config('meridian.account_id', %s, true)", (created["id"],))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("UPDATE accounts SET venue = 'simulator'")
