import io
from collections.abc import Callable

import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.gateway.cli import main

from .conftest import PASSWORD, GatewayDatabaseUrls


@pytest.mark.parametrize("role", ["user", "operator"])
def test_created_user_signs_in_with_the_role_the_operator_gave(
    role: str, create_user: Callable[..., None], new_client: Callable[[], TestClient]
) -> None:
    create_user("justin", role=role)

    response = new_client().post("/v1/sessions", json={"username": "justin", "password": PASSWORD})

    assert response.status_code == 201
    assert response.json() == {"username": "justin", "role": role}


def test_password_is_read_from_stdin_and_stored_only_as_an_argon2_hash(
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MERIDIAN_GATEWAY_OPERATOR_DATABASE_URL", database.operator)
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))

    assert main(["create-user", "justin", "--role", "user"]) == 0

    with psycopg.connect(database.owner) as connection:
        row = connection.execute("SELECT u::text, password_hash FROM users u").fetchone()
    assert row is not None
    assert PASSWORD not in row[0]
    assert row[1].startswith("$argon2id$")
    assert PASSWORD not in "".join(capsys.readouterr())


def test_role_is_required(database: GatewayDatabaseUrls) -> None:
    with pytest.raises(SystemExit):
        main(["create-user", "justin"])


@pytest.mark.parametrize(
    ("username", "password", "message"),
    [
        ("justin", PASSWORD, "already exists"),
        ("Not Valid", PASSWORD, "username"),
        ("someone", "short", "at least 12"),
    ],
)
def test_refused_user_is_reported_without_a_traceback(
    username: str,
    password: str,
    message: str,
    create_user: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_user("justin")
    monkeypatch.setattr("meridian.gateway.cli.read_password", lambda: password)

    assert main(["create-user", username, "--role", "user"]) == 1

    assert message in capsys.readouterr().err


def test_missing_database_url_names_the_variable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MERIDIAN_GATEWAY_OWNER_DATABASE_URL", raising=False)

    assert main(["migrate"]) == 1

    assert "MERIDIAN_GATEWAY_OWNER_DATABASE_URL" in capsys.readouterr().err
