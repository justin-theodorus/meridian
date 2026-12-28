"""The Binance testnet route, against the fake everywhere and against the real testnet on demand.

The real testnet needs a network that reaches it and an HMAC API key made for these tests at
https://testnet.binance.vision. The tests trade on its Venue account and leave no open orders:

    MERIDIAN_TESTNET_API_KEY=... MERIDIAN_TESTNET_API_SECRET=... \
        uv run pytest tests/gateway/test_binance_testnet.py -k real
"""

import asyncio
import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

import httpx2
import pytest
from ledger.service import LedgerService

from meridian.bus import decode_event
from meridian.gateway import GatewaySettings
from meridian.gateway._account_reader import AccountReader
from meridian.gateway._binance_route import BinanceRoute
from meridian.gateway._vault import CredentialVault
from meridian.gateway.binance_testnet import (
    TESTNET_URL,
    TESTNET_WEBSOCKET_URL,
    BinanceTestnet,
    Trade,
)
from meridian.gateway.database import GatewayDatabase
from meridian.gateway.venue import Symbol, VenueCredentials, VenueOrderRef

from .binance_trading import (
    RunGateway,
    StartGateway,
    exposure,
    gateway_runner,
    recorded_fills,
    wait_for,
)
from .conftest import MASTER_KEY, GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, FakeBinance
from .killed_gateway import KillPoint, submit_and_kill
from .saved_events import outbox

REAL_KEY = os.environ.get("MERIDIAN_TESTNET_API_KEY", "")
REAL_SECRET = os.environ.get("MERIDIAN_TESTNET_API_SECRET", "")
MARKET_BUY = {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "0.001"}


@dataclass(frozen=True)
class Testnet:
    __test__ = False

    urls: tuple[str, str]
    credentials: VenueCredentials
    seconds: float
    """How long to wait for anything it does."""

    def get(self, path: str, **parameters: str) -> Any:
        """Ask the testnet itself, past the code under test."""
        query = urlencode({**parameters, "timestamp": time.time_ns() // 1_000_000})
        secret = self.credentials.api_secret.encode()
        signature = hmac.new(secret, query.encode(), hashlib.sha256).hexdigest()
        response = httpx2.get(
            f"{self.urls[0]}{path}?{query}&signature={signature}",
            headers={"X-MBX-APIKEY": self.credentials.api_key},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def orders(self, ref: VenueOrderRef) -> list[dict[str, Any]]:
        """Every order that was placed with this client order ID."""
        orders = self.get("/api/v3/allOrders", symbol="BTCUSDT")
        return [each for each in orders if each["clientOrderId"] == ref.venue_client_order_id]


@pytest.fixture(
    params=[
        "fake",
        pytest.param(
            "real",
            marks=pytest.mark.skipif(
                not (REAL_KEY and REAL_SECRET), reason="no testnet API key in the environment"
            ),
        ),
    ]
)
def testnet(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Testnet:
    if request.param == "real":
        return Testnet(
            (TESTNET_URL, TESTNET_WEBSOCKET_URL), VenueCredentials(REAL_KEY, REAL_SECRET), 60
        )
    fake: FakeBinance = request.getfixturevalue("fake_binance")
    fake.settles_fills = True
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 0)
    return Testnet((fake.url, fake.websocket_url), VenueCredentials(API_KEY, API_SECRET), 10)


@pytest.fixture
def gateway_settings(database: GatewayDatabaseUrls, ledger_api: str) -> GatewaySettings:
    return GatewaySettings(database_url=database.app, master_key=MASTER_KEY, ledger_url=ledger_api)


@pytest.fixture
def binance_testnet(testnet: Testnet) -> BinanceTestnet:
    return BinanceTestnet(*testnet.urls)


@pytest.fixture
def run_gateway(
    start_gateway: StartGateway, create_user: Callable[..., None], testnet: Testnet
) -> RunGateway:
    return gateway_runner(start_gateway, create_user, testnet.credentials)


def venue_records(
    testnet: Testnet, database: GatewayDatabaseUrls, account_id: UUID
) -> tuple[dict[str, Decimal], dict[str, Trade]]:
    async def read() -> tuple[dict[str, Decimal], dict[str, Trade]]:
        gateway_database = GatewayDatabase(database.app)
        await gateway_database.open()
        try:
            accounts = AccountReader(gateway_database, CredentialVault(MASTER_KEY))
            route = BinanceRoute(BinanceTestnet(*testnet.urls), accounts)
            return await route.balances(account_id), await route.trade_history(
                account_id, Symbol.BTCUSDT
            )
        finally:
            await gateway_database.close()

    return asyncio.run(read())


def test_order_is_filled_and_its_fees_are_recorded_as_charged(
    run_gateway: RunGateway, testnet: Testnet, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        ref = trader.place(MARKET_BUY)
        wait_for(trader, ref, "FILLED", "0.001", seconds=testnet.seconds)

    fills = recorded_fills(database, ref)
    balances, trades = venue_records(testnet, database, ref.account_id)
    [order] = testnet.orders(ref)
    assert order["status"] == "FILLED"
    assert sum(fill["quantity"] for fill in fills) == Decimal("0.001")
    # What the testnet says that it charged, which the gateway learned another way.
    assert [
        (fill["venue_fill_id"], fill["fee"], fill["fee_asset"], fill["is_maker"]) for fill in fills
    ] == [
        (fill_id, trade.fee, trade.fee_asset, trade.is_maker)
        for fill_id, trade in trades.items()
        if trade.order_id == order["orderId"]
    ]
    assert {fill["is_maker"] for fill in fills} == {False}
    assert {fill["fee_asset"] for fill in fills} <= balances.keys()


def test_resting_order_is_acknowledged_canceled_and_can_still_be_looked_up(
    run_gateway: RunGateway, testnet: Testnet, binance_testnet: BinanceTestnet
) -> None:
    [best] = httpx2.get(
        f"{testnet.urls[0]}/api/v3/ticker/price", params={"symbols": '["BTCUSDT"]'}
    ).json()
    # Close enough for the testnet's price filter, far enough not to fill.
    price = f"{Decimal(best['price']) * Decimal('0.9'):.2f}"
    with run_gateway() as trader:
        ref = trader.place(MARKET_BUY | {"type": "LIMIT", "price": price})
        wait_for(trader, ref, "ACCEPTED", "0", seconds=testnet.seconds)
        assert trader.cancel(ref).status_code == 202
        canceled = wait_for(trader, ref, "CANCELED", "0", seconds=testnet.seconds)

    assert canceled["reason"] is None
    found = asyncio.run(
        binance_testnet.find_order(testnet.credentials, "BTCUSDT", ref.venue_client_order_id)
    )
    assert found is not None
    assert found.status == "CANCELED"


@pytest.mark.parametrize("kill_point", KillPoint)
def test_gateway_killed_during_a_send_places_the_order_once(
    kill_point: KillPoint,
    run_gateway: RunGateway,
    testnet: Testnet,
    database: GatewayDatabaseUrls,
) -> None:
    with run_gateway() as trader:
        pass
    submit_and_kill(
        database.app, trader, kill_point, key="k", body=MARKET_BUY, testnet_urls=testnet.urls
    )

    with run_gateway() as trader:
        retry = trader.submit(MARKET_BUY, key="k")
        ref = trader.ref(retry.json()["id"])
        wait_for(trader, ref, "FILLED", "0.001", seconds=testnet.seconds)
        assert len(trader.list()) == 1

    assert len(testnet.orders(ref)) == 1
    assert sum(fill["quantity"] for fill in recorded_fills(database, ref)) == Decimal("0.001")
    assert exposure(database, ref) == ("0.001", "0", "0")


def test_clean_account_reconciles_with_zero_differences(
    run_gateway: RunGateway,
    testnet: Testnet,
    database: GatewayDatabaseUrls,
    ledger: LedgerService,
) -> None:
    with run_gateway() as trader:
        for side in ("BUY", "SELL"):
            ref = trader.place(MARKET_BUY | {"side": side})
            wait_for(trader, ref, "FILLED", "0.001", seconds=testnet.seconds)
        fills = outbox(database, "fills")
        ledger.book(decode_event(json.dumps(event).encode()) for event in fills)
        response = trader.client.post(f"/v1/accounts/{trader.account_id}/reconciliations")

    assert response.status_code == 201, response.text
    report = response.json()
    assert report["differences"] == {"balances": [], "fills": [], "positions": []}
    assert report["is_clean"] is True
    assert report["matched_fills"] == len(fills) - 1  # The first is the opening Venue grant.
