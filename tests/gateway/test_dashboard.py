"""How the gateway serves the dashboard, and what a browser on another origin may do with it."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from meridian.gateway import GatewaySettings, create_app

from .conftest import GATEWAY_URL, PASSWORD
from .trader import Trader

PAGE = "<!doctype html><title>Meridian</title>"


@pytest.fixture
def dashboard(tmp_path: Path) -> Path:
    build = tmp_path / "dashboard"
    (build / "assets").mkdir(parents=True)
    (build / "index.html").write_text(PAGE)
    (build / "assets" / "index-abc123.js").write_text("export {}")
    return build


@pytest.fixture
def client(gateway_settings: GatewaySettings, dashboard: Path) -> TestClient:
    settings = replace(gateway_settings, dashboard_directory=dashboard)
    return TestClient(create_app(settings), base_url=GATEWAY_URL)


def test_dashboard_is_served_at_the_root(client: TestClient) -> None:
    page = client.get("/")

    assert (page.status_code, page.text) == (200, PAGE)
    assert client.get("/assets/index-abc123.js").text == "export {}"


@pytest.mark.parametrize("path", ["/", "/index.html", "//", "/./", "/assets/..%2findex.html"])
def test_page_may_load_only_its_own_files_and_never_in_a_frame(
    client: TestClient, path: str
) -> None:
    page = client.get(GATEWAY_URL + path)
    headers = page.headers

    assert page.text == PAGE
    assert headers["cache-control"] == "no-cache"
    policy = headers["content-security-policy"].split("; ")
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert headers["x-content-type-options"] == "nosniff"


def test_browser_asks_for_the_page_again_but_keeps_its_versioned_files(client: TestClient) -> None:
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert "immutable" in client.get("/assets/index-abc123.js").headers["cache-control"]


@pytest.mark.parametrize("path", ["/accounts", "/metrics", "/v1/nothing", "/assets/missing.js"])
def test_dashboard_does_not_hide_that_a_path_is_unknown(client: TestClient, path: str) -> None:
    missing = client.get(path)

    assert missing.status_code == 404
    assert "cache-control" not in missing.headers


def test_unknown_websocket_is_refused(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/nothing"):
        pass


def test_api_docs_stay_available(client: TestClient) -> None:
    docs = client.get("/docs")

    assert docs.status_code == 200
    assert "content-security-policy" not in docs.headers


def test_gateway_without_a_dashboard_serves_none(new_client: Callable[[], TestClient]) -> None:
    assert new_client().get("/").status_code == 404


def test_gateway_does_not_start_without_the_dashboard_it_was_given(
    gateway_settings: GatewaySettings, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match=r"index\.html"):
        create_app(replace(gateway_settings, dashboard_directory=tmp_path))


@pytest.mark.parametrize("origin", ["https://evil.test", "https://gateway.test:3000", "null"])
def test_session_cannot_change_anything_from_another_origin(trader: Trader, origin: str) -> None:
    keys = f"/v1/accounts/{trader.account_id}/api-keys"

    refused = trader.client.post(keys, headers={"Origin": origin})

    assert refused.status_code == 403
    assert trader.client.get(keys).json() == []
    assert trader.client.delete("/v1/sessions", headers={"Origin": origin}).status_code == 403
    assert trader.client.get(keys).status_code == 200


def test_session_can_change_things_from_the_dashboards_own_origin(trader: Trader) -> None:
    created = trader.client.post(
        f"/v1/accounts/{trader.account_id}/api-keys", headers={"Origin": GATEWAY_URL}
    )

    assert created.status_code == 201


def test_api_key_works_from_any_origin(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    secret = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()["secret"]
    headers = {"Authorization": f"Bearer {secret}", "Origin": "https://bot.test"}
    order = {"symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "price": "1", "quantity": "1"}

    submitted = new_client().post(
        f"/v1/accounts/{trader.account_id}/orders",
        json=order,
        headers={**headers, "Idempotency-Key": "one"},
    )

    assert submitted.status_code == 201


def test_sign_in_needs_a_content_type_that_no_foreign_form_can_send(
    create_user: Callable[..., None], new_client: Callable[[], TestClient]
) -> None:
    create_user("justin")

    refused = new_client().post(
        "/v1/sessions",
        content=f'{{"username": "justin", "password": "{PASSWORD}"}}',
        headers={"Content-Type": "text/plain"},
    )

    assert refused.status_code == 422
