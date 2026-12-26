from collections.abc import Callable

import psycopg
from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings, create_app

from .conftest import PASSWORD, GatewayDatabaseUrls


def test_session_cookie_is_http_only_secure_and_same_site(
    create_user: Callable[..., None], new_client: Callable[[], TestClient]
) -> None:
    create_user("justin")

    response = new_client().post("/v1/sessions", json={"username": "justin", "password": PASSWORD})

    attributes = {part.strip().lower() for part in response.headers["set-cookie"].split(";")}
    assert {"httponly", "secure", "samesite=strict", "path=/"} <= attributes
    assert response.cookies["meridian_session"] not in response.text


def test_cookie_can_be_allowed_over_plain_http(
    database: GatewayDatabaseUrls, create_user: Callable[..., None]
) -> None:
    create_user("justin")
    settings = GatewaySettings(database_url=database.app, is_cookie_secure=False)

    with TestClient(create_app(settings)) as client:
        client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
        assert client.get("/v1/accounts").status_code == 200


def test_wrong_password_and_unknown_username_get_the_same_refusal(
    create_user: Callable[..., None], new_client: Callable[[], TestClient]
) -> None:
    create_user("justin")
    client = new_client()

    wrong = client.post("/v1/sessions", json={"username": "justin", "password": "wrong"})
    unknown = client.post("/v1/sessions", json={"username": "nobody", "password": PASSWORD})

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert "set-cookie" not in wrong.headers
    assert client.get("/v1/accounts").status_code == 401


def test_sign_out_ends_the_session_even_for_a_copied_cookie(
    signed_in: Callable[[str], TestClient], new_client: Callable[[], TestClient]
) -> None:
    client = signed_in("justin")
    token = client.cookies["meridian_session"]

    assert client.delete("/v1/sessions").status_code == 204

    assert "meridian_session" not in client.cookies
    thief = new_client()
    thief.cookies.set("meridian_session", token)
    assert thief.get("/v1/accounts").status_code == 401


def test_signing_out_leaves_the_users_other_sessions(
    signed_in: Callable[[str], TestClient], new_client: Callable[[], TestClient]
) -> None:
    laptop = signed_in("justin")
    phone = new_client()
    phone.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})

    laptop.delete("/v1/sessions")

    assert phone.get("/v1/accounts").status_code == 200


def test_sign_out_without_a_session_succeeds(new_client: Callable[[], TestClient]) -> None:
    assert new_client().delete("/v1/sessions").status_code == 204


def test_expired_session_is_refused(
    signed_in: Callable[[str], TestClient], database: GatewayDatabaseUrls
) -> None:
    client = signed_in("justin")
    with psycopg.connect(database.owner) as connection:
        connection.execute("UPDATE sessions SET expires_at = now()")

    assert client.get("/v1/accounts").status_code == 401


def test_session_token_is_stored_only_as_a_hash(
    signed_in: Callable[[str], TestClient], database: GatewayDatabaseUrls
) -> None:
    token = signed_in("justin").cookies["meridian_session"]

    with psycopg.connect(database.owner) as connection:
        row = connection.execute("SELECT token_hash FROM sessions").fetchone()

    assert row is not None
    assert token.encode() not in row[0]
