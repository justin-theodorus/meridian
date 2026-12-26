from collections.abc import Callable
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient


def test_user_creates_several_accounts_and_lists_them_oldest_first(
    signed_in: Callable[[str], TestClient],
) -> None:
    client = signed_in("justin")

    first = client.post("/v1/accounts", json={"venue": "simulator"})
    second = client.post("/v1/accounts", json={"venue": "simulator"})

    assert first.status_code == second.status_code == 201
    assert first.json()["venue"] == "simulator"
    assert client.get("/v1/accounts").json() == [first.json(), second.json()]
    assert client.get(f"/v1/accounts/{first.json()['id']}").json() == first.json()


@pytest.mark.parametrize("body", [{}, {"venue": "binance"}, {"venue": "simulator", "extra": 1}])
def test_account_needs_a_known_venue_and_nothing_else(
    body: dict[str, object], signed_in: Callable[[str], TestClient]
) -> None:
    client = signed_in("justin")

    assert client.post("/v1/accounts", json=body).status_code == 422
    assert client.get("/v1/accounts").json() == []


def test_unknown_account_is_not_found(signed_in: Callable[[str], TestClient]) -> None:
    assert signed_in("justin").get(f"/v1/accounts/{uuid4()}").status_code == 404


def test_every_account_endpoint_requires_authentication(
    new_client: Callable[[], TestClient],
) -> None:
    client = new_client()
    account = f"/v1/accounts/{uuid4()}"

    responses = [
        client.get("/v1/accounts"),
        client.post("/v1/accounts", json={"venue": "simulator"}),
        client.get(account),
        client.get(f"{account}/api-keys"),
        client.post(f"{account}/api-keys"),
        client.delete(f"{account}/api-keys/{uuid4()}"),
    ]

    assert [response.status_code for response in responses] == [401] * len(responses)
