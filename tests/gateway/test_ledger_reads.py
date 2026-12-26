"""Balances and positions: from the Ledger's bus to the gateway's public API."""

from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from ledger.service import LedgerService, fill, grant
from web_server import serving

from meridian.gateway import GatewaySettings, create_app

from .conftest import GATEWAY_URL, MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_venue import FakeVenue
from .trader import LIMIT_BUY, Trader

READS = ["balances", "positions"]


@pytest.fixture
def gateway_settings(database: GatewayDatabaseUrls, ledger_api: str) -> GatewaySettings:
    return GatewaySettings(database_url=database.app, master_key=MASTER_KEY, ledger_url=ledger_api)


def read(trader: Trader, what: str) -> list[dict[str, Any]]:
    response = trader.client.get(f"/v1/accounts/{trader.account_id}/{what}")
    assert response.status_code == 200, response.text
    rows: list[dict[str, Any]] = response.json()
    return rows


def exposure(position: str, open_buy: str, open_sell: str) -> dict[str, str]:
    return {
        "position_quantity": position,
        "open_buy_quantity": open_buy,
        "open_sell_quantity": open_sell,
    }


def test_balances_show_every_asset_the_ledger_booked(trader: Trader, ledger: LedgerService) -> None:
    account_id = UUID(trader.account_id)
    ledger.book(
        [
            grant(account_id, USDT="10000", BNB="2"),
            fill(account_id, "BUY", "0.2", "20000", fee="0.00000001", fee_asset="BNB"),
            fill(account_id, "SELL", "0.1", "25000", fee="2.5"),
        ]
    )

    assert read(trader, "balances") == [
        {"asset": "BNB", "holding": "1.99999999", "fees": "0.00000001", "realized_pnl": "0"},
        {"asset": "BTC", "holding": "0.1", "fees": "0", "realized_pnl": "0"},
        {"asset": "USDT", "holding": "8497.5", "fees": "2.5", "realized_pnl": "500"},
    ]


def test_long_amounts_arrive_without_rounding(trader: Trader, ledger: LedgerService) -> None:
    largest = "9999999999.99999999"
    ledger.book([fill(UUID(trader.account_id), "SELL", largest, largest)])

    [_, quote] = read(trader, "balances")
    assert quote["holding"] == "99999999999999999800.0000000000000001"


def test_new_account_has_no_balances_or_positions(trader: Trader) -> None:
    assert read(trader, "balances") == read(trader, "positions") == []


def test_positions_join_the_ledgers_position_with_the_gateways_exposure(
    trader: Trader, fake_venue: FakeVenue, ledger: LedgerService
) -> None:
    partly_filled = trader.place()
    fake_venue.fill(partly_filled, "0.5", price="50000")
    trader.place({**LIMIT_BUY, "side": "SELL", "quantity": "0.25"})
    ledger.book([fill(UUID(trader.account_id), "BUY", "0.5", "50000")])

    assert read(trader, "positions") == [
        {
            "symbol": "BTCUSDT",
            "quantity": "0.5",
            "average_cost": "50000",
            "exposure": exposure("0.5", "1", "0.25"),
        }
    ]


def test_exposure_does_not_wait_for_the_ledger(trader: Trader, fake_venue: FakeVenue) -> None:
    fake_venue.fill(trader.place({**LIMIT_BUY, "side": "SELL"}), "1.5")
    trader.place({**LIMIT_BUY, "symbol": "ETHUSDT"})

    assert read(trader, "positions") == [
        {
            "symbol": "BTCUSDT",
            "quantity": "0",
            "average_cost": None,
            "exposure": exposure("-1.5", "0", "0"),
        },
        {
            "symbol": "ETHUSDT",
            "quantity": "0",
            "average_cost": None,
            "exposure": exposure("0", "1.5", "0"),
        },
    ]


def test_finished_orders_leave_only_their_fills_in_the_exposure(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    canceled, expired, canceling = (trader.place() for _ in range(3))
    fake_venue.fill(canceled, "0.5")
    trader.cancel(canceled)
    fake_venue.confirm_cancel(canceled)
    fake_venue.expire(expired)
    trader.cancel(canceling)

    [position] = read(trader, "positions")
    assert position["exposure"] == exposure("0.5", "1.5", "0")


def test_symbol_whose_every_order_was_rejected_has_no_position(trader: Trader) -> None:
    trader.set_limits(max_order_notional="1")
    assert trader.submit().json()["status"] == "REJECTED"

    assert read(trader, "positions") == []


def test_each_account_reads_only_its_own_books(
    new_trader: Callable[[str], Trader], fake_venue: FakeVenue, ledger: LedgerService
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    fake_venue.fill(alice.place(), "1.5")
    ledger.book(
        [
            fill(UUID(alice.account_id), "BUY", "1.5", "60000"),
            fill(UUID(bob.account_id), "BUY", "3", "2000", symbol="ETHUSDT"),
        ]
    )

    assert [row["asset"] for row in read(alice, "balances")] == ["BTC", "USDT"]
    assert [row["asset"] for row in read(bob, "balances")] == ["ETH", "USDT"]
    assert [row["symbol"] for row in read(alice, "positions")] == ["BTCUSDT"]
    assert [row["symbol"] for row in read(bob, "positions")] == ["ETHUSDT"]


@pytest.mark.parametrize("what", READS)
def test_only_the_accounts_own_callers_are_forwarded(
    what: str,
    new_trader: Callable[[str], Trader],
    new_client: Callable[[], TestClient],
    ledger: LedgerService,
) -> None:
    alice, bob = new_trader("alice"), new_trader("bob")
    ledger.book([fill(UUID(alice.account_id), "BUY", "1", "100")])
    path = f"/v1/accounts/{alice.account_id}/{what}"
    anonymous = new_client()

    def status_with_key_of(trader: Trader) -> int:
        key = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()["secret"]
        return anonymous.get(path, headers={"Authorization": f"Bearer {key}"}).status_code

    assert status_with_key_of(alice) == 200
    assert status_with_key_of(bob) == 404
    assert bob.client.get(path).status_code == 404
    assert anonymous.get(path).status_code == 401


@pytest.mark.parametrize("what", READS)
def test_the_ledgers_own_paths_are_not_forwarded(
    what: str, trader: Trader, ledger_api: str
) -> None:
    path = f"/accounts/{trader.account_id}/{what}"

    assert httpx.get(ledger_api + path).status_code == 200
    assert trader.client.get(path).status_code == 404


@pytest.fixture(params=["stopped", "failing", "misbehaving"])
def broken_ledger(request: pytest.FixtureRequest) -> Iterator[str]:
    if request.param == "stopped":
        yield "http://127.0.0.1:1"
        return
    app = FastAPI()
    broken = Response("[]", 500) if request.param == "failing" else Response('[{"asset": 1}]')
    app.add_api_route("/{path:path}", lambda path: broken)
    with serving(app) as url:
        yield url


@pytest.mark.parametrize("what", READS)
def test_unusable_answer_from_the_ledger_is_reported_as_unavailable(
    what: str, broken_ledger: str, trader: Trader, database: GatewayDatabaseUrls
) -> None:
    settings = GatewaySettings(
        database_url=database.app, master_key=MASTER_KEY, ledger_url=broken_ledger
    )
    with TestClient(create_app(settings), base_url=GATEWAY_URL) as client:
        client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})

        response = client.get(f"/v1/accounts/{trader.account_id}/{what}")

    assert response.status_code == 503
    assert response.json() == {"detail": "The Ledger is not answering; try again later"}
