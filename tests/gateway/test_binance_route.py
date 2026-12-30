"""What can go wrong between the gateway and the Binance testnet, scripted on the fake."""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from decimal import Decimal
from threading import Event, Timer
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from meridian.gateway._binance_route import _UpdateQueue
from meridian.gateway._order_router import OrderRouter
from meridian.gateway.binance_testnet import (
    BinanceTestnet,
    DuplicateClientOrderIdError,
    RequestRefusedError,
)
from meridian.gateway.database import GatewayDatabase
from meridian.gateway.venue import (
    AcceptanceReported,
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    VenueCredentials,
    VenueOrder,
    VenueOrderRef,
)

from .binance_trading import (
    RunGateway,
    StartGateway,
    create_account,
    exposure,
    gateway_runner,
    recorded_fills,
    wait_for,
    wait_until,
)
from .conftest import GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, Answer, FakeBinance
from .saved_events import outbox
from .trader import LIMIT_BUY, MARKET_SELL, Trader

CREDENTIALS = VenueCredentials(API_KEY, API_SECRET)
NOT_PLACED: Answer = (500, b"")


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)
    monkeypatch.setattr("meridian.gateway._binance_route.RECONNECT_SECONDS", 0.01)
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 0)


@pytest.fixture
def run_gateway(start_gateway: StartGateway, create_user: Callable[..., None]) -> RunGateway:
    return gateway_runner(start_gateway, create_user, CREDENTIALS)


def place(trader: Trader, fake: FakeBinance, **changes: str) -> VenueOrderRef:
    """Place an Order that rests at the testnet, whose stream the gateway then follows."""
    ref = trader.place(LIMIT_BUY | changes)
    wait_until(lambda: fake.streams > 0, "the user data stream")
    return ref


def place_with_unknown_outcome(
    trader: Trader, fake: FakeBinance, answer: Answer, *, is_placed: bool
) -> VenueOrderRef:
    fake.next_order_answer, fake.is_next_order_placed = answer, is_placed
    return trader.place(LIMIT_BUY)


def test_fills_are_recorded_with_the_fee_asset_each_was_charged_in(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.fill(ref.venue_client_order_id, "0.5", fee="0.00012", fee_asset="BNB")
        wait_for(trader, ref, "PARTIALLY_FILLED", "0.5")
        fake_binance.fill(ref.venue_client_order_id, "1", price="59999.99", fee_asset="BTC")
        wait_for(trader, ref, "FILLED", "1.5")

    recorded = recorded_fills(database, ref)
    assert [(str(fill["fee"]), fill["fee_asset"]) for fill in recorded] == [
        ("0.00012", "BNB"),
        ("0.00100000", "BTC"),
    ]
    announced = [event for event in outbox(database, "fills") if "fee_asset" in event]
    assert [event["fee_asset"] for event in announced] == ["BNB", "BTC"]


@pytest.mark.parametrize("is_streamed", [True, False], ids=["stream", "trade history"])
def test_fills_keep_whether_the_order_was_the_maker(
    is_streamed: bool,
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.RECONNECT_SECONDS", 0.3)
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        if not is_streamed:
            fake_binance.disconnect()
        for is_maker in (False, True, None):
            fake_binance.fill(ref.venue_client_order_id, "0.5", is_maker=is_maker)
        wait_for(trader, ref, "FILLED", "1.5")

    assert [fill["is_maker"] for fill in recorded_fills(database, ref)] == [False, True, None]
    announced = [event for event in outbox(database, "fills") if "venue_fill_id" in event]
    assert [event["is_maker"] for event in announced] == [False, True, None]


@pytest.mark.parametrize("is_announced", [True, False])
def test_what_happened_while_the_stream_was_down_is_recorded_once(
    is_announced: bool,
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.RECONNECT_SECONDS", 0.3)
    monkeypatch.setattr("meridian.gateway.binance_testnet._TRADES_PER_PAGE", 2)
    with run_gateway() as trader:
        filled, canceled = (place(trader, fake_binance) for _ in range(2))
        fake_binance.fill(filled.venue_client_order_id, "0.1")
        wait_for(trader, filled, "PARTIALLY_FILLED", "0.1")
        fake_binance.disconnect(announced=is_announced)
        for _ in range(4):
            fake_binance.fill(filled.venue_client_order_id, "0.35")
        fake_binance.fill(canceled.venue_client_order_id, "0.2")
        fake_binance.end(canceled.venue_client_order_id, "CANCELED")

        wait_for(trader, filled, "FILLED", "1.5")
        wait_for(trader, canceled, "CANCELED", "0.2")

    assert len(recorded_fills(database, filled)) == 5


def test_broken_stream_is_counted_as_a_failure(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    def failures() -> float:
        labels = {"venue": "binance_testnet"}
        return REGISTRY.get_sample_value("meridian_venue_stream_failures_total", labels) or 0

    with run_gateway() as trader:
        place(trader, fake_binance)
        before = failures()
        fake_binance.send_raw(json.dumps({"event": {"e": "executionReport"}}))
        wait_until(lambda: failures() > before, "the failure to be counted")


def test_what_happened_while_no_gateway_ran_is_recorded(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
    fake_binance.fill(ref.venue_client_order_id, "1.5")

    with run_gateway() as trader:
        wait_for(trader, ref, "FILLED", "1.5")


def test_fill_recovered_after_a_restart_changes_exposure_once(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
    assert exposure(database, ref) == ("0", "1.5", "0")
    fake_binance.fill(ref.venue_client_order_id, "0.5")

    with run_gateway() as trader:
        wait_for(trader, ref, "PARTIALLY_FILLED", "0.5")
    assert exposure(database, ref) == ("0.5", "1", "0")

    with run_gateway() as trader:  # Its first lookup reports the same fill again.
        wait_until(lambda: fake_binance.streams > 0, "the user data stream")
        fake_binance.fill(ref.venue_client_order_id, "0.25")
        wait_for(trader, ref, "PARTIALLY_FILLED", "0.75")
    assert exposure(database, ref) == ("0.75", "0.75", "0")


@pytest.mark.parametrize(
    ("time_in_force", "venue_status", "status"),
    [("GTC", "CANCELED", "CANCELED"), ("IOC", "EXPIRED", "EXPIRED")],
)
def test_order_found_ended_after_a_restart_leaves_only_its_fills_in_exposure(
    time_in_force: str,
    venue_status: str,
    status: str,
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance, time_in_force=time_in_force)
    fake_binance.fill(ref.venue_client_order_id, "0.5")
    fake_binance.end(ref.venue_client_order_id, venue_status)

    with run_gateway() as trader:
        wait_for(trader, ref, status, "0.5")

    assert exposure(database, ref) == ("0.5", "0", "0")


def test_order_refused_when_sent_again_after_a_restart_leaves_exposure(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        ref = place_with_unknown_outcome(trader, fake_binance, NOT_PLACED, is_placed=False)
    assert exposure(database, ref) == ("0", "1.5", "0")
    refusal = b'{"code": -2010, "msg": "Account has insufficient balance."}'
    fake_binance.next_order_answer, fake_binance.is_next_order_placed = (400, refusal), False

    with run_gateway() as trader:
        wait_for(trader, ref, "REJECTED", "0")

    assert exposure(database, ref) == ("0", "0", "0")


def test_order_does_not_end_before_the_trade_history_has_all_its_fills(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
    fake_binance.fill(ref.venue_client_order_id, "0.5")
    fake_binance.end(ref.venue_client_order_id, "CANCELED")
    fake_binance.hidden_trades = 2

    with run_gateway() as trader:
        wait_for(trader, ref, "CANCELED", "0.5")

    assert fake_binance.hidden_trades == 0


def test_unusable_report_is_made_up_for_by_looking_the_order_up(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.send_raw(json.dumps({"event": {"e": "executionReport", "x": "TRADE"}}))
        fake_binance.fill(ref.venue_client_order_id, "1.5")
        wait_for(trader, ref, "FILLED", "1.5")


def test_cancel_asked_for_by_the_user_is_reported_under_the_orders_own_id(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.fill(ref.venue_client_order_id, "0.5")
        assert trader.cancel(ref).json()["status"] == "PENDING_CANCEL"
        assert wait_for(trader, ref, "CANCELED", "0.5")["reason"] is None

    assert fake_binance.order(ref.venue_client_order_id).status == "CANCELED"


@pytest.mark.parametrize("message", ["Unknown order sent.", "Market is closed."])
def test_only_an_unknown_order_has_nothing_to_cancel(
    message: str, binance_testnet: BinanceTestnet, fake_binance: FakeBinance
) -> None:
    refusal = json.dumps({"code": -2011, "msg": message}).encode()
    fake_binance.next_answer = (400, refusal)
    canceling = binance_testnet.cancel_order(CREDENTIALS, "BTCUSDT", "any")

    if message == "Unknown order sent.":
        assert asyncio.run(canceling) is False
    else:
        with pytest.raises(RequestRefusedError):
            asyncio.run(canceling)


def test_cancel_the_testnet_did_not_answer_is_repeated_after_a_restart(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.next_answer = (503, b"")
        trader.cancel(ref)
        assert trader.progress(ref) == ("PENDING_CANCEL", "0")

    with run_gateway() as trader:
        wait_for(trader, ref, "CANCELED", "0")


def test_cancel_that_a_fill_beat_changes_nothing(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.fill_before_cancel = "1.5"
        assert trader.cancel(ref).status_code == 202
        wait_for(trader, ref, "FILLED", "1.5")


@pytest.mark.parametrize(
    ("time_in_force", "venue_status", "reason", "status", "expected_reason"),
    [
        ("IOC", "EXPIRED", "UNFILLED_IOC_QUANTITY_EXPIRED", "EXPIRED", None),
        ("IOC", "EXPIRED_IN_MATCH", None, "EXPIRED", None),
        (
            *("GTC", "EXPIRED", "EXCHANGE_CANCELED"),
            *("CANCELED", "ended by the Venue: EXCHANGE_CANCELED"),
        ),
        ("GTC", "EXPIRED_IN_MATCH", None, "CANCELED", "ended by the Venue: EXPIRED_IN_MATCH"),
    ],
)
@pytest.mark.parametrize("is_streamed", [True, False])
def test_order_ended_by_the_venue_is_expired_only_if_it_was_ioc(
    is_streamed: bool,
    time_in_force: str,
    venue_status: str,
    reason: str | None,
    status: str,
    expected_reason: str | None,
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance, time_in_force=time_in_force)
        if is_streamed:
            fake_binance.end(ref.venue_client_order_id, venue_status, reason)
            assert wait_for(trader, ref, status)["reason"] == expected_reason
            return
    fake_binance.end(ref.venue_client_order_id, venue_status, reason)
    with run_gateway() as trader:
        assert wait_for(trader, ref, status)["reason"] == expected_reason


def test_market_order_that_the_book_cannot_fill_expires(
    run_gateway: RunGateway, fake_binance: FakeBinance, monkeypatch: pytest.MonkeyPatch
) -> None:
    def expire(client_order_id: str, *_: object, **__: object) -> None:
        fake_binance.end(client_order_id, "EXPIRED", "INSUFFICIENT_LIQUIDITY")

    with run_gateway() as trader:
        place(trader, fake_binance)
        monkeypatch.setattr(fake_binance, "fill", expire)
        wait_for(trader, trader.place(MARKET_SELL), "EXPIRED", "0")


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (
            (400, b'{"code": -2010, "msg": "Account has insufficient balance."}'),
            "Account has insufficient balance.",
        ),
        ((400, b'{"code": -1013, "msg": "Filter failure: LOT_SIZE"}'), "Filter failure: LOT_SIZE"),
        ((401, b'{"code": -2015, "msg": "Invalid API-key."}'), "Invalid API-key."),
        ((429, b'{"code": -1015, "msg": "Too many new orders."}'), "Too many new orders."),
        ((403, b"<html>blocked</html>"), "HTTP 403"),
    ],
)
def test_order_the_testnet_refuses_is_rejected_with_its_reason(
    answer: Answer, reason: str, run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place_with_unknown_outcome(trader, fake_binance, answer, is_placed=False)
        assert trader.order(ref)["reason"] == reason
        assert trader.progress(ref) == ("REJECTED", "0")


@pytest.mark.parametrize(
    "answer",
    [
        (504, b'{"code": -1007, "msg": "Timeout waiting for response from backend server."}'),
        (400, b'{"code": -1006, "msg": "An unexpected response was received."}'),
        (503, b'{"code": -1008, "msg": "Server is currently overloaded."}'),
        (502, b"<html>bad gateway</html>"),
        (400, b"not json"),
        (302, b""),
    ],
)
@pytest.mark.parametrize("is_placed", [True, False])
def test_order_with_an_unknown_outcome_is_on_the_testnet_once_after_a_restart(
    is_placed: bool, answer: Answer, run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place_with_unknown_outcome(trader, fake_binance, answer, is_placed=is_placed)
        if is_placed:
            wait_for(trader, ref, "ACCEPTED", "0")
        else:
            assert trader.progress(ref) == ("PENDING_SEND", "0")

    with run_gateway() as trader:
        wait_for(trader, ref, "ACCEPTED", "0")

    assert [order.client_order_id for order in fake_binance.orders] == [ref.venue_client_order_id]
    assert len(fake_binance.submits) == (1 if is_placed else 2)
    assert all(submit.items() >= {"quantity": "1.5"}.items() for submit in fake_binance.submits)


def test_order_that_fills_before_the_lookup_is_not_sent_again(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        ref = place_with_unknown_outcome(trader, fake_binance, (500, b""), is_placed=True)
    fake_binance.fill(ref.venue_client_order_id, "1.5")

    with run_gateway() as trader:
        wait_for(trader, ref, "FILLED", "1.5")

    assert len(fake_binance.submits) == 1


def test_submit_that_arrives_after_the_first_lookup_is_not_repeated(
    run_gateway: RunGateway, fake_binance: FakeBinance, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_gateway() as trader:
        ref = place_with_unknown_outcome(trader, fake_binance, NOT_PLACED, is_placed=False)
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 1.5)
    late = Timer(0.7, fake_binance.place_late, [fake_binance.submits[0]])

    with run_gateway() as trader:
        late.start()
        wait_for(trader, ref, "ACCEPTED", "0")
    late.join()

    assert len(fake_binance.submits) == len(fake_binance.orders) == 1


def test_order_that_lands_after_its_cancel_is_canceled_again(
    run_gateway: RunGateway, fake_binance: FakeBinance, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The submit can still arrive, so the cancel's lookup gives up before it says "not found".
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 60)
    monkeypatch.setattr("meridian.gateway._order_router.VENUE_TIMEOUT_SECONDS", 0.5)
    with run_gateway() as trader:
        place(trader, fake_binance)
        ref = place_with_unknown_outcome(trader, fake_binance, NOT_PLACED, is_placed=False)
        trader.cancel(ref)
        assert trader.progress(ref) == ("PENDING_CANCEL", "0")
        fake_binance.place_late(fake_binance.submits[-1])
        wait_for(trader, ref, "CANCELED", "0")


def test_fill_that_the_first_lookup_missed_is_found_by_the_second(
    run_gateway: RunGateway, fake_binance: FakeBinance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.SECOND_LOOK_SECONDS", 0.2)
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
    fake_binance.fill(ref.venue_client_order_id, "1.5")
    fake_binance.stale_lookups = 1

    with run_gateway() as trader:
        wait_for(trader, ref, "FILLED", "1.5")


@pytest.mark.parametrize(
    ("last_fill", "status", "filled"), [(None, "CANCELED", "0.5"), ("1", "FILLED", "1.5")]
)
def test_missed_fill_is_recorded_before_the_order_ends(
    last_fill: str | None,
    status: str,
    filled: str,
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
    fake_binance.fill(ref.venue_client_order_id, "0.5")
    fake_binance.stale_lookups = 1

    with run_gateway() as trader:
        wait_until(lambda: fake_binance.stale_lookups == 0, "the lookup that misses the fill")
        wait_until(lambda: fake_binance.streams == 1, "the user data stream")
        if last_fill:
            fake_binance.fill(ref.venue_client_order_id, last_fill)
        else:
            fake_binance.end(ref.venue_client_order_id, "CANCELED")
        wait_for(trader, ref, status, filled)


def test_gateway_stopped_while_recording_an_update_closes_its_streams(
    run_gateway: RunGateway, fake_binance: FakeBinance, monkeypatch: pytest.MonkeyPatch
) -> None:
    is_recording = Event()
    left_open: list[str] = []

    async def record_forever(*_: object) -> None:
        is_recording.set()
        await asyncio.Event().wait()

    async def close(database: GatewayDatabase) -> None:
        names = (task.get_name() for task in asyncio.all_tasks())
        left_open.extend(name for name in names if name.startswith("follow Account"))
        await close_database(database)

    close_database = GatewayDatabase.close
    monkeypatch.setattr(OrderRouter, "_record", record_forever)
    with run_gateway() as trader:
        monkeypatch.setattr(GatewayDatabase, "close", close)
        place(trader, fake_binance)
        assert is_recording.wait(10)

    assert left_open == []


def test_order_whose_every_fill_was_streamed_needs_no_trade_history(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        place(trader, fake_binance)
        ref = place(trader, fake_binance)
        fake_binance.hidden_trades = 1
        for _ in range(3):
            fake_binance.fill(ref.venue_client_order_id, "0.5")
        wait_for(trader, ref, "FILLED", "1.5")

    assert fake_binance.hidden_trades == 1


def test_refusal_is_stored_without_what_the_database_cannot_hold(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    message = json.dumps({"code": -1013, "msg": "\0Filter failure: " + "x" * 10_000}).encode()
    with run_gateway() as trader:
        ref = place_with_unknown_outcome(trader, fake_binance, (400, message), is_placed=False)
        reason = trader.order(ref)["reason"]

    assert reason.startswith("Filter failure: xxx")
    assert len(reason) == 200


def test_client_order_id_in_use_is_never_taken_for_a_refusal(
    binance_testnet: BinanceTestnet, fake_binance: FakeBinance
) -> None:
    order = VenueOrder(
        ref=VenueOrderRef(UUID(int=1), "in-use"),
        symbol=Symbol.BTCUSDT,
        side=Side.BUY,
        type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        price=Decimal("60000.00000000"),
        quantity=Decimal("10.00000000"),
    )
    asyncio.run(binance_testnet.place_order(CREDENTIALS, order))

    with pytest.raises(DuplicateClientOrderIdError):
        asyncio.run(binance_testnet.place_order(CREDENTIALS, order))

    assert (fake_binance.submits[0]["quantity"], fake_binance.submits[0]["price"]) == (
        "10",
        "60000",
    )


def test_nothing_is_sent_while_the_testnet_asks_to_wait(
    binance_testnet: BinanceTestnet, fake_binance: FakeBinance
) -> None:
    limited = b'{"code": -1003, "msg": "Too much request weight used."}'
    fake_binance.next_answer = (429, limited, {"Retry-After": "1"})

    for _ in range(3):
        with pytest.raises(RequestRefusedError):
            asyncio.run(binance_testnet.find_order(CREDENTIALS, "BTCUSDT", "any"))
    assert fake_binance.requests == 1

    time.sleep(1.1)
    assert asyncio.run(binance_testnet.find_order(CREDENTIALS, "BTCUSDT", "any")) is None


def test_every_account_trades_and_is_followed_on_its_own_venue_account(
    signed_in: Callable[[str], TestClient], fake_binance: FakeBinance
) -> None:
    fake_binance.keys["BobsKey"] = "BobsSecret"
    traders = {}
    for username, credentials in (
        ("alice", CREDENTIALS),
        ("bob", VenueCredentials("BobsKey", "BobsSecret")),
    ):
        client = signed_in(username)
        traders[username] = Trader(client, create_account(client, credentials))
    refs = {username: trader.place(LIMIT_BUY) for username, trader in traders.items()}
    wait_until(lambda: fake_binance.streams == 2, "both user data streams")

    assert {order.api_key for order in fake_binance.orders} == {API_KEY, "BobsKey"}
    for username, trader in traders.items():
        fake_binance.fill(refs[username].venue_client_order_id, "1.5")
        wait_for(trader, refs[username], "FILLED", "1.5")


def test_trade_id_that_returns_after_a_venue_reset_is_another_fill(
    run_gateway: RunGateway, fake_binance: FakeBinance
) -> None:
    with run_gateway() as trader:
        first = place(trader, fake_binance)
        trade_id = fake_binance.fill(first.venue_client_order_id, "1.5")["id"]
        wait_for(trader, first, "FILLED", "1.5")
        fake_binance.reset()
        place(trader, fake_binance)
        second = place(trader, fake_binance)
        assert fake_binance.fill(second.venue_client_order_id, "1.5")["id"] == trade_id
        wait_for(trader, second, "FILLED", "1.5")


def test_only_the_gateway_may_ask_which_accounts_have_open_orders(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    query = "SELECT account_id::text, venue FROM accounts_with_open_orders()"
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        with psycopg.connect(database.app) as connection:
            assert connection.execute(query).fetchall() == [(trader.account_id, "binance_testnet")]
        fake_binance.fill(ref.venue_client_order_id, "1.5")
        wait_for(trader, ref, "FILLED")

    with psycopg.connect(database.app) as connection:
        assert connection.execute(query).fetchall() == []
    with (
        psycopg.connect(database.operator) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute(query)


def test_venue_credentials_are_never_logged_by_the_order_route(
    run_gateway: RunGateway, fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.disconnect()
        fake_binance.fill(ref.venue_client_order_id, "0.5")
        trader.cancel(ref)
        wait_for(trader, ref, "CANCELED", "0.5")
        place_with_unknown_outcome(trader, fake_binance, NOT_PLACED, is_placed=False)
        fake_binance.keys.clear()
        trader.place(LIMIT_BUY)
        fake_binance.disconnect()
        wait_until(lambda: "code -2015" in caplog.text, "a refused subscription")

    # The fake's own log is the other side of the wire.
    ours = "".join(
        record.getMessage() + str(record.exc_text)
        for record in caplog.records
        if record.name != "websockets.server"
    )
    assert "testnet" in ours
    assert API_KEY not in ours
    assert API_SECRET not in ours


def test_the_oldest_update_waits_until_the_next_one_is_asked_for() -> None:
    queue = _UpdateQueue()
    older, newer = (AcceptanceReported(VenueOrderRef(uuid4(), each)) for each in "ab")

    async def take() -> None:
        assert queue.waiting_since() is None
        queue.put_nowait(older)
        since = queue.waiting_since()
        assert since is not None
        queue.put_nowait(newer)
        assert await queue.first() is older
        assert queue.waiting_since() == since
        queue.drop_first()
        assert await queue.first() is newer
        queue.drop_first()
        assert queue.waiting_since() is None

    asyncio.run(asyncio.wait_for(take(), 10))
