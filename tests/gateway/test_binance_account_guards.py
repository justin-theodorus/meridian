"""What keeps a Binance-routed Account from being created although its credentials work."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import anyio
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from postgres_cluster import PostgresCluster
from sqlalchemy import create_engine

from meridian.gateway import GatewaySettings
from meridian.gateway.binance_testnet import BinanceTestnet, Holdings
from meridian.gateway.cli import main
from meridian.gateway.venue import VenueCredentials

from .conftest import GatewayDatabaseUrls
from .fake_binance import API_KEY, BINANCE_ACCOUNT, FakeBinance

CHECKS = 3
# Long enough that nothing refills while a test runs.
WINDOW_SECONDS = 3600
IN_USE = {"detail": "This Venue account already backs an Account"}
SECOND_KEY = {
    "venue": "binance_testnet",
    "venue_credentials": {"api_key": "SecondKey", "api_secret": "SecondSecret"},
}


@pytest.fixture
def gateway_settings(gateway_settings: GatewaySettings) -> GatewaySettings:
    return replace(
        gateway_settings,
        credential_check_limit=CHECKS,
        credential_check_window_seconds=WINDOW_SECONDS,
    )


@pytest.fixture
def second_key(fake_binance: FakeBinance) -> dict[str, Any]:
    """Creates an Account with another API key of the same testnet account."""
    fake_binance.keys["SecondKey"] = "SecondSecret"
    fake_binance.account_ids["SecondKey"] = fake_binance.account_ids[API_KEY]
    return SECOND_KEY


def saved(database: GatewayDatabaseUrls) -> tuple[int, ...]:
    """How many Accounts, Venue grants and events there are."""
    with psycopg.connect(database.owner) as connection:
        row = connection.execute(
            "SELECT (SELECT count(*) FROM accounts), (SELECT count(*) FROM venue_grants), "
            "(SELECT count(*) FROM outbox)"
        ).fetchone()
    assert row is not None
    return tuple(row)


@pytest.mark.parametrize("is_other_key", [False, True])
@pytest.mark.parametrize("is_other_user", [False, True])
def test_second_account_on_a_testnet_account_is_refused_alike_for_everyone(
    is_other_user: bool,
    is_other_key: bool,
    signed_in: Callable[[str], TestClient],
    second_key: dict[str, Any],
    database: GatewayDatabaseUrls,
) -> None:
    first = signed_in("alice")
    second = signed_in("bob") if is_other_user else first
    assert first.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 201

    refused = second.post("/v1/accounts", json=second_key if is_other_key else BINANCE_ACCOUNT)

    assert (refused.status_code, refused.json()) == (409, IN_USE)
    assert saved(database) == (1, 1, 1)


def test_racing_creations_on_a_testnet_account_leave_one_account(
    signed_in: Callable[[str], TestClient],
    second_key: dict[str, Any],
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients = [signed_in("alice"), signed_in("bob")]
    checked = 0
    check = BinanceTestnet.holdings

    async def check_together(testnet: BinanceTestnet, credentials: VenueCredentials) -> Holdings:
        # Both must have passed the check before either Account is saved.
        nonlocal checked
        holdings = await check(testnet, credentials)
        checked += 1
        with anyio.fail_after(10):
            while checked < 2:
                await anyio.sleep(0.01)
        return holdings

    monkeypatch.setattr(BinanceTestnet, "holdings", check_together)

    def create(client: TestClient, body: dict[str, Any]) -> int:
        return client.post("/v1/accounts", json=body).status_code

    with ThreadPoolExecutor(2) as pool:
        statuses = list(pool.map(create, clients, [BINANCE_ACCOUNT, second_key]))

    assert sorted(statuses) == [201, 409]
    assert saved(database) == (1, 1, 1)


def test_each_testnet_account_can_back_an_account_of_the_same_user(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    fake_binance.keys["SecondKey"] = "SecondSecret"
    client = signed_in("alice")

    created = [client.post("/v1/accounts", json=body) for body in (BINANCE_ACCOUNT, SECOND_KEY)]

    assert [response.status_code for response in created] == [201, 201]


def test_testnet_account_id_is_in_no_response(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    client = signed_in("alice")
    created = client.post("/v1/accounts", json=BINANCE_ACCOUNT)
    refused = client.post("/v1/accounts", json=BINANCE_ACCOUNT)

    for response in (created, refused, client.get("/v1/accounts")):
        assert str(fake_binance.account_ids[API_KEY]) not in response.text


@pytest.mark.parametrize("asset", ["SGD", "IDR"])
@pytest.mark.parametrize(("free", "locked"), [("0.01", "0"), ("0", "5")])
def test_testnet_account_with_a_fiat_balance_is_refused(
    free: str,
    locked: str,
    asset: str,
    signed_in: Callable[[str], TestClient],
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
) -> None:
    client = signed_in("alice")
    held = fake_binance.balances
    fake_binance.balances = [*held, {"asset": asset, "free": free, "locked": locked}]

    refused = client.post("/v1/accounts", json=BINANCE_ACCOUNT)

    assert refused.status_code == 409
    assert refused.json() == {
        "detail": f"The Venue account holds {asset}, which an Account on an external Venue cannot"
    }
    assert saved(database) == (0, 0, 0)
    # The refusal does not take the testnet account either.
    fake_binance.balances = held
    assert client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 201


def test_zero_fiat_balance_is_no_balance(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    fake_binance.next_answer = (
        200,
        b'{"uid": 1, "balances": [{"asset": "SGD", "free": "0.00", "locked": "0.00"}]}',
    )

    assert signed_in("alice").post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 201


def test_user_over_the_credential_check_limit_is_refused_without_calling_binance(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    alice = signed_in("alice")
    fake_binance.keys.clear()  # Checks that fail count too.
    for _ in range(CHECKS):
        assert alice.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 422

    refused = alice.post("/v1/accounts", json=BINANCE_ACCOUNT)

    assert refused.status_code == 429
    assert refused.json() == {"detail": "Too many checks of Venue credentials; try again later"}
    refill_seconds = WINDOW_SECONDS // CHECKS
    assert refill_seconds - 60 < int(refused.headers["Retry-After"]) <= refill_seconds
    assert fake_binance.requests == CHECKS


def test_user_over_the_credential_check_limit_affects_nobody_else(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    alice, bob = signed_in("alice"), signed_in("bob")
    while alice.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code != 429:
        pass
    fake_binance.keys["SecondKey"] = "SecondSecret"

    assert bob.post("/v1/accounts", json=SECOND_KEY).status_code == 201


def test_only_requests_that_would_reach_binance_count_towards_the_limit(
    signed_in: Callable[[str], TestClient],
) -> None:
    client = signed_in("alice")
    for _ in range(CHECKS + 1):
        assert client.post("/v1/accounts", json={"venue": "simulator"}).status_code == 201
        assert client.post("/v1/accounts", json={"venue": "binance_testnet"}).status_code == 422

    assert client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code == 201
    while client.post("/v1/accounts", json=BINANCE_ACCOUNT).status_code != 429:
        pass
    assert client.post("/v1/accounts", json={"venue": "simulator"}).status_code == 201


def test_accounts_from_before_venue_account_ids_survive_the_upgrade(
    postgres: PostgresCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "gateway_before_venue_account_ids"
    postgres.create_database(name)
    owner = postgres.url("postgres", name)
    upgrade_to(owner, "0012")
    with psycopg.connect(owner) as connection:
        connection.execute(
            """
            WITH owner AS (
                INSERT INTO users (username, password_hash, role) VALUES ('alice', 'x', 'user')
                RETURNING id)
            INSERT INTO accounts (user_id, venue, venue_credentials_encrypted)
            SELECT id, 'binance_testnet', 'sealed' FROM owner
            """
        )
    monkeypatch.setenv("MERIDIAN_GATEWAY_OWNER_DATABASE_URL", owner)

    assert main(["migrate"]) == 0

    with psycopg.connect(owner) as connection:
        assert connection.execute("SELECT venue, venue_account_id FROM accounts").fetchall() == [
            ("binance_testnet", None)
        ]
        with pytest.raises(psycopg.errors.CheckViolation):
            connection.execute(
                "INSERT INTO accounts (user_id, venue, venue_credentials_encrypted) "
                "SELECT id, 'binance_testnet', 'sealed' FROM users"
            )


def upgrade_to(database_url: str, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", "meridian.gateway:migrations")
    engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(database_url))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
    engine.dispose()
