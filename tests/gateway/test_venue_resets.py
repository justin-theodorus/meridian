"""The testnet wipes itself without notice; the gateway finds out and starts over (ADR 0007)."""

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
import pytest

from meridian.gateway._account_reader import AccountReader
from meridian.gateway._exposure import Exposure, trading_day_of
from meridian.gateway._reset_detection import find_reset
from meridian.gateway.binance_testnet import BinanceTestnet
from meridian.gateway.venue import ResetReported, Side, Symbol, VenueCredentials, VenueOrderRef

from .binance_trading import (
    RunGateway,
    StartGateway,
    exposure,
    gateway_runner,
    wait_for,
    wait_until,
)
from .conftest import GatewayDatabaseUrls
from .fake_binance import API_KEY, API_SECRET, FakeBinance
from .fake_marks import FakeMarks
from .saved_events import outbox, query
from .trader import LIMIT_BUY, Trader

CHECK_SECONDS = 0.05


@pytest.fixture(autouse=True)
def _look_often(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)
    monkeypatch.setattr("meridian.gateway._binance_route.RECONNECT_SECONDS", 0.01)
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 0)
    monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", CHECK_SECONDS)
    monkeypatch.setattr("meridian.gateway._reset_detection.SECOND_LOOK_SECONDS", 0.05)


@pytest.fixture
def run_gateway(start_gateway: StartGateway, create_user: Callable[..., None]) -> RunGateway:
    return gateway_runner(start_gateway, create_user, VenueCredentials(API_KEY, API_SECRET))


def place(trader: Trader, fake: FakeBinance, **changes: str) -> VenueOrderRef:
    ref = trader.place(LIMIT_BUY | changes)
    wait_until(lambda: fake.streams > 0, "the user data stream")
    return ref


def resets(database: GatewayDatabaseUrls) -> list[dict[str, Any]]:
    return [event for event in outbox(database, "fills") if event["event_type"] == "venue_reset"]


def wait_for_reset(database: GatewayDatabaseUrls, count: int = 1) -> dict[str, Any]:
    wait_until(lambda: len(resets(database)) >= count, "the Venue reset event")
    found = resets(database)
    assert len(found) == count
    return found[-1]


def look_several_times(fake: FakeBinance) -> None:
    """Let the gateway look for a reset a few times over."""
    before = fake.requests
    wait_until(lambda: fake.requests >= before + 12, "several looks at the testnet")


def test_reset_cancels_open_orders_and_starts_from_the_new_grant(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        untouched = place(trader, fake_binance)
        partly_filled = place(trader, fake_binance)
        fake_binance.fill(partly_filled.venue_client_order_id, "0.5")
        wait_for(trader, partly_filled, "PARTIALLY_FILLED", "0.5")
        assert exposure(database, untouched) == ("0.5", "2.5", "0")

        fake_binance.reset(BTC="2", USDT="12000.5", IDR="0")

        event = wait_for_reset(database)
        assert trader.progress(untouched) == ("CANCELED", "0")
        assert trader.progress(partly_filled) == ("CANCELED", "0.5")
        assert {trader.order(ref)["reason"] for ref in (untouched, partly_filled)} == {
            "venue reset"
        }
        assert exposure(database, untouched) == ("0", "0", "0")

        time.sleep(10 * CHECK_SECONDS)  # The same reset is reported only once.
        assert resets(database) == [event]

    assert event["account_id"] == trader.account_id
    assert event["venue"] == "binance_testnet"
    assert event["balances"] == {"BTC": "2", "USDT": "12000.5"}
    # The reset ends the stream of events that the Ledger had to book before it.
    assert outbox(database, "fills")[-1] == event
    assert [(each["status"], each["reason"]) for each in outbox(database, "orders")[-2:]] == [
        ("CANCELED", "venue reset")
    ] * 2
    grants = query(database.owner, "SELECT balances FROM venue_grants ORDER BY granted_at")
    assert grants == [({"BTC": "1.00000000", "USDT": "10000.00000000"},), (event["balances"],)]


def test_reset_while_no_gateway_ran_and_no_order_was_open_is_detected(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.fill(ref.venue_client_order_id, "1.5")
        wait_for(trader, ref, "FILLED")
    assert exposure(database, ref) == ("1.5", "0", "0")
    fake_binance.reset()

    with run_gateway() as trader:
        wait_for_reset(database)
        assert trader.progress(ref) == ("FILLED", "1.5")

    assert exposure(database, ref) == ("0", "0", "0")


def test_every_later_reset_is_detected_too(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        for number in (1, 2):
            ref = place(trader, fake_binance)
            wait_for(trader, ref, "ACCEPTED")
            fake_binance.reset(USDT=str(number))
            assert wait_for_reset(database, number)["balances"] == {"USDT": str(number)}
            assert trader.order(ref)["reason"] == "venue reset"


def test_order_placed_since_the_reset_stays_open(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", 1)
    with run_gateway() as trader:
        lost = place(trader, fake_binance)
        fake_binance.reset()
        kept = place(trader, fake_binance)
        fake_binance.hold(USDT="4000", BTC="1", locked_usdt="6000")
        fake_binance.fill(kept.venue_client_order_id, "0.5")
        wait_for(trader, kept, "PARTIALLY_FILLED", "0.5")

        wait_for_reset(database)
        assert trader.progress(lost) == ("CANCELED", "0")
        assert trader.progress(kept) == ("PARTIALLY_FILLED", "0.5")
        # The 0.5 it bought before the gateway found out is part of the new grant.
        assert exposure(database, kept) == ("0", "1", "0")

        fake_binance.fill(kept.venue_client_order_id, "1")
        wait_for(trader, kept, "FILLED", "1.5")
    assert exposure(database, kept) == ("1", "0", "0")


def test_reset_with_many_open_orders_paces_its_lookups(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._reset_detection.LOOKUPS_PER_SECOND", 2)
    monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", 1)
    with run_gateway() as trader:
        refs = [place(trader, fake_binance) for _ in range(5)]
        fake_binance.reset()
        started = time.monotonic()
        wait_for_reset(database)

        assert time.monotonic() - started > 4  # Three batches in each of the two looks.
        assert {trader.order(ref)["reason"] for ref in refs} == {"venue reset"}


def test_order_that_may_have_been_wiped_before_its_acknowledgement_is_not_sent_again(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        wait_for(trader, place(trader, fake_binance), "ACCEPTED")
        fake_binance.next_order_answer = (500, b"")
        fake_binance.is_next_order_placed = False
        unknown = trader.place()
    fake_binance.reset()
    submits = len(fake_binance.submits)

    with run_gateway() as trader:
        wait_for_reset(database)
        assert trader.progress(unknown) == ("CANCELED", "0")
        assert trader.order(unknown)["reason"] == "venue reset"
        time.sleep(0.3)  # Send recovery tries again every 10 ms.
    assert len(fake_binance.submits) == submits
    assert exposure(database, unknown) == ("0", "0", "0")


def test_submit_that_can_still_arrive_delays_the_reset(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.SETTLE_SECONDS", 1)
    with run_gateway() as trader:
        place(trader, fake_binance)
        fake_binance.next_order_answer = (500, b"")
        fake_binance.is_next_order_placed = False
        started = time.monotonic()
        late = trader.place()
        fake_binance.reset()
        time.sleep(0.5)
        assert resets(database) == []
        fake_binance.place_late(fake_binance.submits[-1])

        wait_for_reset(database)
        assert time.monotonic() - started < 5
        wait_for(trader, late, "ACCEPTED")
    assert exposure(database, late) == ("0", "1.5", "0")


def test_reset_that_wipes_an_order_kept_by_the_one_before_is_detected(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", 0.5)
    with run_gateway() as trader:
        place(trader, fake_binance)
        fake_binance.reset()
        kept = place(trader, fake_binance)
        wait_for_reset(database)
        fake_binance.fill(kept.venue_client_order_id, "1.5")
        wait_for(trader, kept, "FILLED")
        assert exposure(database, kept) == ("1.5", "0", "0")

        fake_binance.reset()
        wait_for_reset(database, 2)
    assert exposure(database, kept) == ("0", "0", "0")


def test_reset_waits_for_the_new_grant(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        place(trader, fake_binance)
        fake_binance.reset(USDT="0")
        look_several_times(fake_binance)
        assert resets(database) == []

        fake_binance.hold(USDT="10000")
        assert wait_for_reset(database)["balances"] == {"USDT": "10000"}


def test_no_reset_is_seen_in_lookups_that_lag(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    fake_binance.hold(BTC="1", USDT="10000")
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        wait_for(trader, ref, "ACCEPTED")
        fake_binance.missed_lookups = 2  # The whole first look, but not the second.
        look_several_times(fake_binance)

        assert fake_binance.missed_lookups == 0
        assert trader.progress(ref) == ("ACCEPTED", "0")
    assert resets(database) == []


@pytest.mark.parametrize("is_filled", [False, True])
def test_no_reset_is_seen_while_the_balances_still_show_the_orders(
    is_filled: bool,
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
) -> None:
    fake_binance.hold(BTC="1", USDT="100000", BNB="1")
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        if is_filled:
            fake_binance.fill(ref.venue_client_order_id, "1.5", fee="0.001", fee_asset="BNB")
            wait_for(trader, ref, "FILLED")
            fake_binance.hold(BTC="2.5", USDT="10000", BNB="0.999")
        else:
            fake_binance.hold(BTC="1", USDT="10000", BNB="1", locked_usdt="90000")
        before = trader.progress(ref)
        fake_binance.missed_lookups = 1_000_000
        look_several_times(fake_binance)

        assert trader.progress(ref) == before
    assert resets(database) == []


def test_unreachable_testnet_is_no_reset(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        ref = place(trader, fake_binance)
        fake_binance.keys.clear()
        look_several_times(fake_binance)

        assert trader.progress(ref) == ("ACCEPTED", "0")
    assert resets(database) == []


def test_fill_recorded_while_the_reset_was_looked_into_is_announced_before_it(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Otherwise the Ledger would close the fill's effect without the grant having it."""
    kept: list[VenueOrderRef] = []
    reports: list[ResetReported] = []

    async def find_then_fill(
        testnet: BinanceTestnet, accounts: AccountReader, account_id: UUID, **options: Any
    ) -> ResetReported | None:
        report = await find_reset(testnet, accounts, account_id, **options)
        if report is not None:
            if not reports:
                fake_binance.fill(kept[0].venue_client_order_id, "0.5")
                while (await accounts.read_record(account_id)).fill_count == report.fill_count:
                    await asyncio.sleep(0.01)
                fake_binance.hold(BTC="1.5", USDT="7000")
            reports.append(report)
        return report

    monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", 0.5)
    monkeypatch.setattr("meridian.gateway._binance_route.find_reset", find_then_fill)
    with run_gateway() as trader:
        place(trader, fake_binance)
        fake_binance.reset()
        kept.append(place(trader, fake_binance))
        event = wait_for_reset(database)

    assert len(reports) == 2
    assert [each["event_type"] for each in outbox(database, "fills")] == [
        "venue_granted",
        "fill_recorded",
        "venue_reset",
    ]
    assert event["balances"] == {"BTC": "1.5", "USDT": "7000"}


def test_fill_the_gateway_has_not_heard_of_delays_the_reset(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._binance_route.RECONNECT_SECONDS", 1.5)
    with run_gateway() as trader:
        place(trader, fake_binance)
        monkeypatch.setattr("meridian.gateway._binance_route.RESET_CHECK_SECONDS", 0.3)
        fake_binance.disconnect()
        fake_binance.reset()
        kept = trader.place()
        fake_binance.fill(kept.venue_client_order_id, "0.5")
        started = time.monotonic()
        wait_for_reset(database)

        assert time.monotonic() - started > 0.5
        assert trader.progress(kept) == ("PARTIALLY_FILLED", "0.5")
    assert [each["event_type"] for each in outbox(database, "fills")][-2:] == [
        "fill_recorded",
        "venue_reset",
    ]


def test_reset_keeps_what_was_lost_today(
    run_gateway: RunGateway, fake_binance: FakeBinance, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as trader:
        for side, price in (("BUY", "60000"), ("SELL", "50000")):
            ref = place(trader, fake_binance, side=side, quantity="1")
            fake_binance.fill(ref.venue_client_order_id, "1", price=price)
            wait_for(trader, ref, "FILLED")
        fake_binance.reset()
        wait_for_reset(database)

        trader.set_limits(daily_loss_limit="10000")
        refused = trader.submit()
        assert refused.json()["status"] == "REJECTED", refused.text


def test_reset_after_part_of_an_overnight_position_was_closed_keeps_the_loss_of_that_part(
    run_gateway: RunGateway,
    fake_binance: FakeBinance,
    fake_marks: FakeMarks,
    database: GatewayDatabaseUrls,
) -> None:
    fake_marks.set_opening("BTCUSDT", "50000")
    fake_marks.set("BTCUSDT", "50000")
    with run_gateway() as trader:
        bought = place(trader, fake_binance, quantity="2")
        fake_binance.fill(bought.venue_client_order_id, "2", price="60000")
        wait_for(trader, bought, "FILLED")
        with psycopg.connect(database.owner) as connection:
            connection.execute("UPDATE exposures SET trading_day = trading_day - 1")
        sold = place(trader, fake_binance, side="SELL", quantity="1")
        fake_binance.fill(sold.venue_client_order_id, "1", price="49000")
        wait_for(trader, sold, "FILLED")
        fake_binance.reset()
        wait_for_reset(database)

        trader.set_limits(daily_loss_limit="1000.01")
        assert trader.submit().json()["status"] == "PENDING_SEND"
        trader.set_limits(daily_loss_limit="1000")
        assert trader.submit().json()["status"] == "REJECTED"


def test_reset_does_not_change_the_daily_loss_of_an_overnight_position_traded_today() -> None:
    marks = FakeMarks()
    marks.set_opening("BTCUSDT", "190")
    marks.set("BTCUSDT", "180")
    now = datetime.now(UTC)
    today = trading_day_of(now)
    one, zero = Decimal(1), Decimal(0)
    unused = Exposure(Symbol.BTCUSDT, zero, zero, zero, zero, zero, None, None, zero, zero)
    overnight = unused.with_fill(Side.BUY, Decimal(100), one, now - timedelta(days=1))
    traded = overnight.with_fill(Side.BUY, Decimal(200), one, now).with_fill(
        Side.SELL, Decimal(180), one, now
    )

    for held, daily_pnl in ((overnight, -10), (traded, -30)):
        assert held.daily_pnl(today, marks) == daily_pnl
        wiped = held.after_venue_reset(today, marks)
        assert wiped.position_qty == 0
        marks.set("BTCUSDT", "500")
        assert wiped.daily_pnl(today, marks) == daily_pnl
        marks.set("BTCUSDT", "180")
