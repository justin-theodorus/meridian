from collections.abc import Callable
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from .conftest import GatewayDatabaseUrls


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def create_account(client: TestClient) -> str:
    response = client.post("/v1/accounts", json={"venue": "simulator"})
    assert response.status_code == 201, response.text
    return f"/v1/accounts/{response.json()['id']}"


def test_key_is_shown_once_and_stored_only_as_a_hash(
    signed_in: Callable[[str], TestClient], database: GatewayDatabaseUrls
) -> None:
    client = signed_in("justin")
    account = create_account(client)

    response = client.post(f"{account}/api-keys")

    assert response.status_code == 201
    created = response.json()
    secret = created.pop("secret")
    assert secret.startswith(created["prefix"])
    listed = client.get(f"{account}/api-keys")
    assert listed.json() == [created]
    assert secret not in listed.text
    with psycopg.connect(database.owner) as connection:
        row = connection.execute("SELECT k::text, key_hash FROM api_keys k").fetchone()
    assert row is not None
    assert secret not in row[0]
    assert secret.encode() not in row[1]


def test_key_addresses_its_own_account_only(
    signed_in: Callable[[str], TestClient], new_client: Callable[[], TestClient]
) -> None:
    owner = signed_in("justin")
    account = create_account(owner)
    same_users_other_account = create_account(owner)
    other_users_account = create_account(signed_in("mallory"))
    bot = new_client()
    bot.headers.update(bearer(owner.post(f"{account}/api-keys").json()["secret"]))

    assert bot.get(account).status_code == 200
    assert bot.get(same_users_other_account).status_code == 404
    assert bot.get(other_users_account).status_code == 404


def test_key_cannot_list_or_create_accounts_or_manage_keys(
    signed_in: Callable[[str], TestClient], new_client: Callable[[], TestClient]
) -> None:
    owner = signed_in("justin")
    account = create_account(owner)
    created = owner.post(f"{account}/api-keys").json()
    bot = new_client()
    bot.headers.update(bearer(created["secret"]))

    responses = [
        bot.get("/v1/accounts"),
        bot.post("/v1/accounts", json={"venue": "simulator"}),
        bot.get(f"{account}/api-keys"),
        bot.post(f"{account}/api-keys"),
        bot.delete(f"{account}/api-keys/{created['id']}"),
    ]

    assert [response.status_code for response in responses] == [403] * len(responses)


def test_revoked_key_stops_working_and_stays_listed(
    signed_in: Callable[[str], TestClient], new_client: Callable[[], TestClient]
) -> None:
    owner = signed_in("justin")
    account = create_account(owner)
    revoked = owner.post(f"{account}/api-keys").json()
    kept = owner.post(f"{account}/api-keys").json()

    assert owner.delete(f"{account}/api-keys/{revoked['id']}").status_code == 204

    bot = new_client()
    assert bot.get(account, headers=bearer(revoked["secret"])).status_code == 401
    assert bot.get(account, headers=bearer(kept["secret"])).status_code == 200
    first, second = owner.get(f"{account}/api-keys").json()
    assert first["revoked_at"] is not None
    assert second["revoked_at"] is None
    # Revoking again is harmless and keeps the original time.
    assert owner.delete(f"{account}/api-keys/{revoked['id']}").status_code == 204
    assert owner.get(f"{account}/api-keys").json()[0] == first


def test_key_is_only_revoked_through_its_own_account(
    signed_in: Callable[[str], TestClient],
) -> None:
    client = signed_in("justin")
    account = create_account(client)
    other_account = create_account(client)
    key = client.post(f"{account}/api-keys").json()

    assert client.delete(f"{other_account}/api-keys/{key['id']}").status_code == 404
    assert client.delete(f"{account}/api-keys/{uuid4()}").status_code == 404
    assert client.get(f"{account}/api-keys").json()[0]["revoked_at"] is None


@pytest.mark.parametrize("header", ["Bearer nonsense", "Bearer mrd_", "Basic abc", "Bearer"])
def test_bad_credentials_are_refused_even_next_to_a_valid_session(
    header: str, signed_in: Callable[[str], TestClient]
) -> None:
    client = signed_in("justin")
    account = create_account(client)

    assert client.get(account, headers={"Authorization": header}).status_code == 401
