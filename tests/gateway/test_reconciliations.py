"""Reconciliation of an Account on the fake Binance testnet, through the gateway's public API."""

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from threading import Timer
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from httpx2 import Response
from ledger.service import LedgerService

from meridian.bus import decode_event
from meridian.gateway import GatewaySettings
from meridian.gateway.venue import VenueCredentials

from .binance_trading import (
    RunGateway,
    StartGateway,
    create_account,
    gateway_runner,
    wait_for,
    wait_until,
)
from .conftest import MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, FakeBinance
from .saved_events import outbox, query
from .trader import LIMIT_BUY, Trader

HEADER = "record,asset,amount,venue_fill_id,symbol,side,price,quantity,fee,fee_asset,filled_at"
NO_DIFFERENCES: dict[str, list[Any]] = {"balances": [], "fills": [], "positions": []}


@pytest.fixture(autouse=True)
def _hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._reconciliations.RETRY_SECONDS", 0.05)
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 0)
    monkeypatch.setattr("meridian.gateway._binance_route.RECORDS_INTERVAL_SECONDS", 0)
    monkeypatch.setattr("meridian.gateway._reset_detection.SECOND_LOOK_SECONDS", 0.05)


@pytest.fixture
def gateway_settings(database: GatewayDatabaseUrls, ledger_api: str) -> GatewaySettings:
    return GatewaySettings(database_url=database.app, master_key=MASTER_KEY, ledger_url=ledger_api)


@pytest.fixture
def run_gateway(
    start_gateway: StartGateway, create_user: Callable[..., None], fake_binance: FakeBinance
) -> RunGateway:
    fake_binance.settles_fills = True
    fake_binance.hold(BTC="1", USDT="100000", BNB="1")
    return gateway_runner(start_gateway, create_user, VenueCredentials(API_KEY, API_SECRET))


@pytest.fixture
def book(database: GatewayDatabaseUrls, ledger: LedgerService) -> Callable[[], None]:
    """Let the Ledger book all that the gateway has published so far."""

    def deliver() -> None:
        ledger.book(decode_event(json.dumps(event).encode()) for event in outbox(database, "fills"))

    return deliver


def url(trader: Trader) -> str:
    return f"/v1/accounts/{trader.account_id}/reconciliations"


def upload(trader: Trader, *rows: str) -> Response:
    return trader.client.post(
        url(trader), content="\n".join([HEADER, *rows]), headers={"Content-Type": "text/csv"}
    )


def reconcile(trader: Trader) -> dict[str, Any]:
    return report_of(trader.client.post(url(trader)))


def report_of(response: Response) -> dict[str, Any]:
    assert response.status_code == 201, response.text
    report: dict[str, Any] = response.json()
    return report


def trade(trader: Trader, fake: FakeBinance, side: str, quantity: str, **fill: Any) -> str:
    """Fill a whole Order, and return the Venue fill ID."""
    ref = trader.place(LIMIT_BUY | {"side": side, "quantity": quantity})
    wait_until(lambda: fake.streams > 0, "the user data stream")
    filled = fake.fill(ref.venue_client_order_id, quantity, **{"fee_asset": "USDT", **fill})
    wait_for(trader, ref, "FILLED")
    return fill_id(filled)


def fill_id(trade: dict[str, Any]) -> str:
    return f"{trade['symbol']}-{trade['orderId']}-{trade['id']}"


def test_clean_account_reconciles_with_zero_differences(
    run_gateway: RunGateway, fake_binance: FakeBinance, book: Callable[[], None]
) -> None:
    fake_binance.hold(BTC="1", USDT="100000", BNB="1", ETH="3", IDR="10000", SGD="2.5")
    with run_gateway() as trader:
        trade(trader, fake_binance, "BUY", "0.5", price="60000.01", fee="0.0005", fee_asset="BTC")
        trade(
            trader,
            fake_binance,
            "SELL",
            "0.25",
            price="61234.57",
            fee="0.00000001",
            fee_asset="BNB",
        )
        trader.place(LIMIT_BUY | {"side": "SELL"})
        book()

        report = reconcile(trader)

        assert report["is_clean"] is True
        assert report["differences"] == NO_DIFFERENCES
        assert (report["source"], report["matched_fills"], report["earlier_fills"]) == (
            "venue_api",
            2,
            0,
        )
        assert trader.client.get(f"{url(trader)}/{report['id']}").json() == report


def test_every_seeded_difference_is_reported(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    book: Callable[[], None],
    database: GatewayDatabaseUrls,
) -> None:
    fake_binance.hold(BTC="1", USDT="100000", BNB="1", ETH="3")
    with run_gateway() as trader:
        trade(trader, fake_binance, "BUY", "0.5", price="60000", fee="0.001", fee_asset="BNB")
        lost = trade(
            trader, fake_binance, "BUY", "0.1", price="50000", fee="0.002", fee_asset="BNB"
        )
        changed = trade(
            trader, fake_binance, "SELL", "0.2", price="60000", fee="1", fee_asset="USDT"
        )
        book()
        [lost_order] = [each for each in fake_binance.orders if each.quantity == Decimal("0.1")]
        lost_order.trades.clear()
        [changed_order] = [each for each in fake_binance.orders if each.quantity == Decimal("0.2")]
        changed_order.trades[0]["price"] = "60001"
        fake_binance.settles_fills = False
        extra = fake_binance.trade_elsewhere(quantity="0.3")
        fake_binance.credit("BTC", Decimal("0.00000001"))
        fake_binance.credit("ETH", Decimal(-3))
        fake_binance.credit("DOGE", Decimal(7))
        execute(database, "UPDATE exposures SET position_qty = 0.5 WHERE symbol = 'BTCUSDT'")
        execute(
            database,
            "INSERT INTO exposures (account_id, symbol, position_qty) VALUES (%s, 'ETHUSDT', -2)",
            trader.account_id,
        )

        report = reconcile(trader)

        assert trader.client.get(f"{url(trader)}/{report['id']}").json() == report
    assert report["is_clean"] is False
    assert (report["matched_fills"], report["earlier_fills"]) == (1, 0)
    differences = report["differences"]
    assert differences["balances"] == [
        {"asset": "BTC", "venue": "1.40000001", "ledger": "1.4"},
        {"asset": "DOGE", "venue": "7", "ledger": "0"},
        {"asset": "ETH", "venue": "0", "ledger": "3"},
    ]
    assert differences["positions"] == [
        {"symbol": "BTCUSDT", "gateway": "0.5", "ledger": "0.4"},
        {"symbol": "ETHUSDT", "gateway": "-2", "ledger": "0"},
    ]
    fills = {
        each["venue_fill_id"]: (each["venue"], each["ledger"]) for each in differences["fills"]
    }
    assert fills == {
        lost: (None, {"BNB": "-0.002", "BTC": "0.1", "USDT": "-5000"}),
        changed: ({"BTC": "-0.2", "USDT": "11999.2"}, {"BTC": "-0.2", "USDT": "11999"}),
        fill_id(extra): ({"BTC": "0.3", "USDT": "-18000.001"}, None),
    }


def execute(database: GatewayDatabaseUrls, sql: str, *parameters: object) -> None:
    with psycopg.connect(database.owner) as connection:
        connection.execute(sql.encode(), parameters)


def test_trades_from_before_the_account_belong_to_its_opening_grant(
    run_gateway: RunGateway, fake_binance: FakeBinance, book: Callable[[], None]
) -> None:
    fake_binance.trade_elsewhere()
    with run_gateway() as trader:
        trade(trader, fake_binance, "BUY", "0.1")
        book()
        report = reconcile(trader)

    assert report["is_clean"] is True
    assert (report["matched_fills"], report["earlier_fills"]) == (1, 1)


def test_fill_that_is_still_on_its_way_is_no_difference(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    book: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._reconciliations.RETRY_SECONDS", 1.5)
    with run_gateway() as trader:
        book()
        trade(trader, fake_binance, "BUY", "0.1")
        timer = Timer(0.5, book)
        timer.start()
        report = reconcile(trader)
        timer.join()

    assert report["is_clean"] is True
    assert report["matched_fills"] == 1


def test_only_the_last_try_is_saved(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    book: Callable[[], None],
    ledger: LedgerService,
) -> None:
    with run_gateway() as trader:
        book()
        fake_binance.credit("BTC", Decimal(1))
        report = reconcile(trader)

    saved = ledger.query(
        "SELECT id::text FROM reconciliations WHERE owner_account_id = %s", trader.account_id
    )
    assert saved == [(report["id"],)]


def test_nothing_is_compared_across_a_venue_reset(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    book: Callable[[], None],
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = {
        "detail": "The Account's latest Venue grant or Venue reset is not booked yet; "
        "try again later"
    }
    with run_gateway() as trader:
        trade(trader, fake_binance, "BUY", "0.1")
        trader.place()
        book()
        fake_binance.reset(BTC="2", USDT="50000")

        undetected = trader.client.post(url(trader))
        assert (undetected.status_code, undetected.json()) == (503, pending)
        from_csv = upload(trader, "balance,BTC,2,,,,,,,,", "balance,USDT,50000,,,,,,,,")
        assert (from_csv.status_code, from_csv.json()) == (503, pending)

    monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", 0.05)
    fake_binance.trade_elsewhere()
    with run_gateway() as trader:
        wait_until(
            lambda: outbox(database, "fills")[-1]["event_type"] == "venue_reset", "the reset"
        )
        not_booked = trader.client.post(url(trader))
        assert (not_booked.status_code, not_booked.json()) == (503, pending)

        book()
        report = reconcile(trader)
        assert report["is_clean"] is True
        # The trade from before the reset was detected is part of the new grant.
        assert (report["matched_fills"], report["earlier_fills"]) == (0, 1)
        granted = query(database.owner, "SELECT max(granted_at) FROM venue_grants")
        assert datetime.fromisoformat(report["period_started_at"]) == granted[0][0]

        trade(trader, fake_binance, "SELL", "0.2")
        book()
        report = reconcile(trader)
        assert report["is_clean"] is True
        assert (report["matched_fills"], report["earlier_fills"]) == (1, 1)


def test_account_whose_grant_is_not_booked_yet_cannot_be_reconciled(
    run_gateway: RunGateway,
) -> None:
    with run_gateway() as trader:
        assert trader.client.post(url(trader)).status_code == 503


def test_simulator_account_has_nothing_to_reconcile(trader: Trader) -> None:
    for response in (trader.client.post(url(trader)), upload(trader)):
        assert response.status_code == 409
        assert response.json() == {
            "detail": "Only an Account on an external Venue can be reconciled"
        }


def test_unreachable_venue_is_reported_as_unavailable(
    run_gateway: RunGateway, fake_binance: FakeBinance, book: Callable[[], None]
) -> None:
    with run_gateway() as trader:
        book()
        fake_binance.next_answer = (500, b"")
        assert trader.client.post(url(trader)).status_code == 503
        fake_binance.keys.clear()
        assert trader.client.post(url(trader)).status_code == 422


def test_csv_is_compared_instead_of_the_venues_api(
    run_gateway: RunGateway, fake_binance: FakeBinance, book: Callable[[], None]
) -> None:
    with run_gateway() as trader:
        known = trade(
            trader, fake_binance, "BUY", "0.5", price="60000", fee="0.001", fee_asset="BNB"
        )
        book()
        fake_binance.credit("BTC", Decimal(5))
        fake_binance.trade_elsewhere()
        now = datetime.now(UTC).isoformat()
        known_row = f"fill,,,{known},BTCUSDT,BUY,60000.00,0.50,0.001,BNB,{now}"
        balances = ["balance,BTC,1.5,,,,,,,,", "balance,USDT,70000,,,,,,,,"]

        clean = report_of(upload(trader, *balances, "balance,BNB,0.999,,,,,,,,", known_row))
        assert (clean["source"], clean["is_clean"], clean["matched_fills"]) == ("csv", True, 1)

        unknown_row = f"fill,,,ETHUSDT-1-1,ETHUSDT,SELL,2000,1,0,BNB,{now}"
        report = report_of(upload(trader, *balances, "balance,BNB,2,,,,,,,,", unknown_row))

    assert report["differences"]["balances"] == [{"asset": "BNB", "venue": "2", "ledger": "0.999"}]
    fills = {
        each["venue_fill_id"]: (each["venue"], each["ledger"])
        for each in report["differences"]["fills"]
    }
    assert fills == {
        known: (None, {"BNB": "-0.001", "BTC": "0.5", "USDT": "-30000"}),
        "ETHUSDT-1-1": ({"ETH": "-1", "USDT": "2000"}, None),
    }


def test_unusable_csv_is_refused_with_the_lines_that_are_wrong(
    run_gateway: RunGateway,
) -> None:
    with run_gateway() as trader:
        response = upload(
            trader,
            "balance,BTC,1,,,,,,,,",
            "balance,BTC,2,,,,,,,,",
            "balance,ETH,1e9,,,,,,,,",
            "balance,ETH,1,x,,,,,,,",
            "fill,,,id,BTCUSDT,BUY,1,0,0,BNB,2026-01-01T00:00:00Z",
            "fill,,,id,BTCUSDT,BUY,1,1,0,BNB,20260102",
            "fill,,,id,BTCUSDT,BUY,1,1,0,BNB,1767312000",
            "balance, BTC,1,,,,,,,,",
        )

        assert response.status_code == 422
        problems = response.json()["detail"]
        assert [problem.split(":")[0] for problem in problems] == [
            f"line {number}" for number in range(3, 10)
        ]


def test_body_that_is_no_csv_or_too_large_is_refused(
    run_gateway: RunGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_gateway() as trader:
        assert trader.client.post(url(trader), json={}).status_code == 415
        monkeypatch.setattr("meridian.gateway._reconciliations.MAX_CSV_BYTES", 100)
        assert upload(trader, "balance,BTC,1,,,,,,,,").status_code == 413


def test_reconciliations_of_an_account_are_rate_limited(
    run_gateway: RunGateway, book: Callable[[], None]
) -> None:
    with run_gateway() as trader:
        book()
        for _ in range(5):
            reconcile(trader)
        refused = trader.client.post(url(trader))

    assert refused.status_code == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 12


def test_reports_stay_within_their_account(
    run_gateway: RunGateway,
    create_user: Callable[..., None],
    book: Callable[[], None],
    fake_binance: FakeBinance,
) -> None:
    fake_binance.keys["OtherKey"] = "OtherSecret"
    with run_gateway() as trader:
        book()
        report_url = f"{url(trader)}/{reconcile(trader)['id']}"
        key = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()["secret"]
        own_other = create_account(trader.client, VenueCredentials("OtherKey", "OtherSecret"))
        report_id = report_url.rpartition("/")[2]

        client = trader.client
        assert client.get(f"{url(trader)}/{uuid4()}").status_code == 404
        assert (
            client.get(f"/v1/accounts/{own_other}/reconciliations/{report_id}").status_code == 404
        )
        client.cookies.clear()
        assert client.get(report_url).status_code == 401
        bot = {"Authorization": f"Bearer {key}"}
        assert client.get(report_url, headers=bot).status_code == 200

        create_user("mallory")
        client.post("/v1/sessions", json={"username": "mallory", "password": PASSWORD})
        assert client.get(report_url).status_code == 404
        assert client.post(url(trader)).status_code == 404


def test_readings_of_the_venues_records_are_spaced_out(
    run_gateway: RunGateway, book: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.RECORDS_INTERVAL_SECONDS", 0.5)
    with run_gateway() as trader:
        book()
        started = time.monotonic()
        for _ in range(3):
            reconcile(trader)

    assert time.monotonic() - started >= 1


def test_csv_is_compared_while_the_venue_is_unreachable(
    run_gateway: RunGateway, fake_binance: FakeBinance, book: Callable[[], None]
) -> None:
    with run_gateway() as trader:
        trader.place()
        book()
        fake_binance.keys.clear()
        balances = ["balance,BTC,1,,,,,,,,", "balance,USDT,100000,,,,,,,,", "balance,BNB,1,,,,,,,,"]

        assert report_of(upload(trader, *balances))["is_clean"] is True


def test_refused_uploads_do_not_count_towards_the_limit(
    run_gateway: RunGateway, book: Callable[[], None]
) -> None:
    with run_gateway() as trader:
        book()
        for _ in range(6):
            assert upload(trader, "nonsense").status_code == 422
        reconcile(trader)
