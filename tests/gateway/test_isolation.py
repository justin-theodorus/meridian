"""Account isolation (ADR 0010): the API's filters, then the database with the filters left out."""

from collections.abc import Callable
from contextlib import closing
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings, create_app

from .conftest import MASTER_KEY, GatewayDatabaseUrls

NO_LIMITS = {
    "max_position": {"BTCUSDT": None, "ETHUSDT": None},
    "max_order_notional": None,
    "daily_loss_limit": None,
}


@pytest.fixture
def alice(signed_in: Callable[[str], TestClient]) -> TestClient:
    return signed_in("alice")


@pytest.fixture
def bob(signed_in: Callable[[str], TestClient]) -> TestClient:
    return signed_in("bob")


def account_with_key(client: TestClient) -> tuple[str, str]:
    account_id = client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
    key_id = client.post(f"/v1/accounts/{account_id}/api-keys").json()["id"]
    return account_id, key_id


def test_user_cannot_reach_another_users_account_through_the_api(
    alice: TestClient, bob: TestClient
) -> None:
    account_id, key_id = account_with_key(alice)
    account = f"/v1/accounts/{account_id}"

    responses = [
        bob.get(account),
        bob.get(f"{account}/api-keys"),
        bob.post(f"{account}/api-keys"),
        bob.delete(f"{account}/api-keys/{key_id}"),
        bob.get(f"{account}/limits"),
        bob.put(f"{account}/limits", json=NO_LIMITS),
        bob.get(f"{account}/kill-switch"),
        bob.post(f"{account}/kill-switch", json={"action": "engage"}),
    ]

    assert [response.status_code for response in responses] == [404] * len(responses)
    assert bob.get("/v1/accounts").json() == []
    [key] = alice.get(f"{account}/api-keys").json()
    assert key["revoked_at"] is None


def user_id_of(database: GatewayDatabaseUrls, account_id: str) -> str:
    with psycopg.connect(database.owner) as connection:
        row = connection.execute(
            "SELECT user_id::text FROM accounts WHERE id = %s", (account_id,)
        ).fetchone()
    assert row is not None
    return str(row[0])


def test_queries_without_an_account_filter_touch_only_the_scoped_account(
    alice: TestClient, bob: TestClient, database: GatewayDatabaseUrls
) -> None:
    alices_account, alices_key = account_with_key(alice)
    bobs_account, bobs_key = account_with_key(bob)

    with closing(psycopg.connect(database.app)) as connection:
        connection.execute("SELECT set_config('meridian.account_id', %s, true)", (bobs_account,))
        accounts = connection.execute("SELECT id::text FROM accounts").fetchall()
        keys = connection.execute("SELECT id::text FROM api_keys").fetchall()
        revoked = connection.execute(
            "UPDATE api_keys SET revoked_at = now() RETURNING id::text"
        ).fetchall()
        connection.commit()

    assert accounts == [(bobs_account,)]
    assert keys == revoked == [(bobs_key,)]
    [alices] = alice.get(f"/v1/accounts/{alices_account}/api-keys").json()
    assert alices["id"] == alices_key
    assert alices["revoked_at"] is None


def test_unfiltered_account_list_shows_only_the_scoped_users_accounts(
    alice: TestClient, bob: TestClient, database: GatewayDatabaseUrls
) -> None:
    account_with_key(alice)
    bobs_account, _ = account_with_key(bob)

    with closing(psycopg.connect(database.app)) as connection:
        connection.execute(
            "SELECT set_config('meridian.user_id', %s, true)", (user_id_of(database, bobs_account),)
        )
        accounts = connection.execute("SELECT id::text FROM accounts").fetchall()

    assert accounts == [(bobs_account,)]


def test_transaction_without_a_scope_sees_nothing_even_on_a_reused_connection(
    alice: TestClient, database: GatewayDatabaseUrls
) -> None:
    account_id, _ = account_with_key(alice)

    with closing(psycopg.connect(database.app)) as connection:
        for _ in range(2):
            assert connection.execute("SELECT * FROM accounts").fetchall() == []
            assert connection.execute("SELECT * FROM api_keys").fetchall() == []
            connection.execute("SELECT set_config('meridian.account_id', %s, true)", (account_id,))
            assert len(connection.execute("SELECT * FROM accounts").fetchall()) == 1
            connection.commit()


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO api_keys (account_id, key_hash, prefix) VALUES (%(alices)s, 'h', 'p')",
        "INSERT INTO accounts (user_id, venue) VALUES (%(alice)s, 'simulator')",
        "UPDATE accounts SET venue = 'simulator'",
        "UPDATE api_keys SET account_id = %(alices)s",
        "DELETE FROM accounts",
    ],
)
def test_writes_outside_the_scope_or_to_fixed_columns_are_refused(
    statement: str, alice: TestClient, bob: TestClient, database: GatewayDatabaseUrls
) -> None:
    alices_account, _ = account_with_key(alice)
    bobs_account, _ = account_with_key(bob)
    alices_user_id = user_id_of(database, alices_account)

    with closing(psycopg.connect(database.app)) as connection:
        connection.execute("SELECT set_config('meridian.account_id', %s, true)", (bobs_account,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                statement.encode(), {"alices": alices_account, "alice": alices_user_id}
            )


def test_every_account_scoped_table_has_row_level_security(
    database: GatewayDatabaseUrls,
) -> None:
    with psycopg.connect(database.owner) as connection:
        tables: dict[str, bool] = dict(
            connection.execute(
                """
                SELECT c.relname, c.relrowsecurity FROM pg_class c
                WHERE c.relkind IN ('r', 'p') AND c.relnamespace = 'public'::regnamespace
                  AND (c.relname = 'accounts' OR EXISTS (
                    SELECT FROM pg_attribute a
                    WHERE a.attrelid = c.oid AND a.attname = 'account_id' AND NOT a.attisdropped))
                """
            ).fetchall()
        )

    expected = {
        "accounts",
        "api_keys",
        "orders",
        "fills",
        "outbox",
        "venue_grants",
        "exposures",
        "risk_limits",
        "kill_switches",
    }
    assert expected <= tables.keys()
    assert all(tables.values()), tables


def test_gateway_role_can_move_a_venues_cursor_but_not_remove_it(
    database: GatewayDatabaseUrls,
) -> None:
    with closing(psycopg.connect(database.app, autocommit=True)) as connection:
        connection.execute("INSERT INTO venue_cursors (venue, position) VALUES ('simulator', 1)")
        connection.execute("UPDATE venue_cursors SET position = 2")
        for statement in (b"DELETE FROM venue_cursors", b"UPDATE venue_cursors SET venue = 'x'"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(statement)


def test_gateway_refuses_to_start_with_a_role_that_escapes_row_level_security(
    database: GatewayDatabaseUrls,
) -> None:
    app = create_app(GatewaySettings(database_url=database.owner, master_key=MASTER_KEY))

    with pytest.raises(RuntimeError, match="row-level security"), TestClient(app):
        pass


def test_unknown_account_and_foreign_account_look_the_same(
    alice: TestClient, bob: TestClient
) -> None:
    account_id, _ = account_with_key(alice)

    foreign = bob.get(f"/v1/accounts/{account_id}")
    unknown = bob.get(f"/v1/accounts/{uuid4()}")

    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json() == unknown.json()
