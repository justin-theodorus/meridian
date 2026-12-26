"""Exposure and risk limits, seen through which Orders the gateway rejects."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway.venue import VenueOrderRef, VenueRejectedError

from .conftest import MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_marks import FakeMarks
from .fake_venue import TIMEOUT_SECONDS, FakeVenue
from .saved_events import outbox
from .trader import Trader

NO_LIMITS = {
    "max_position": {"BTCUSDT": None, "ETHUSDT": None},
    "max_order_notional": None,
    "daily_loss_limit": None,
}
SOME_LIMITS = {
    "max_position": {"BTCUSDT": "100000", "ETHUSDT": None},
    "max_order_notional": "50000.5",
    "daily_loss_limit": "1000",
}


def limit_order(side: str, quantity: str, price: str = "100", symbol: str = "BTCUSDT") -> Any:
    return {"symbol": symbol, "side": side, "type": "LIMIT", "price": price, "quantity": quantity}


def market_order(side: str, quantity: str, symbol: str = "BTCUSDT") -> Any:
    return {"symbol": symbol, "side": side, "type": "MARKET", "quantity": quantity}


def outcome(trader: Trader, body: Any) -> tuple[str, str | None]:
    response = trader.submit(body)
    assert response.status_code == 201, response.text
    order = response.json()
    return order["status"], order["reason"]


def is_rejected(trader: Trader, body: Any) -> bool:
    status, reason = outcome(trader, body)
    assert (status, reason is None) in {("PENDING_SEND", True), ("REJECTED", False)}
    return status == "REJECTED"


def trade(
    trader: Trader,
    fake_venue: FakeVenue,
    side: str,
    quantity: str,
    price: str,
    *,
    symbol: str = "BTCUSDT",
    filled_at: datetime | None = None,
) -> None:
    ref = trader.place(limit_order(side, quantity, price, symbol))
    fake_venue.fill(ref, quantity, price=price, filled_at=filled_at)
    assert trader.progress(ref)[0] == "FILLED"


def start_of_trading_day() -> datetime:
    """The last 00:00 in Singapore, which is 16:00 UTC."""
    now = datetime.now(UTC)
    start = now.replace(hour=16, minute=0, second=0, microsecond=0)
    return start if start <= now else start - timedelta(days=1)


# Limits


def test_new_account_has_no_limits(trader: Trader) -> None:
    response = trader.client.get(trader.limits_url)

    assert (response.status_code, response.json()) == (200, NO_LIMITS)


def test_updated_limits_are_returned_and_replaced(trader: Trader) -> None:
    updated = trader.client.put(trader.limits_url, json=SOME_LIMITS)

    assert (updated.status_code, updated.json()) == (200, SOME_LIMITS)
    assert trader.client.get(trader.limits_url).json() == SOME_LIMITS

    trader.client.put(trader.limits_url, json=NO_LIMITS)

    assert trader.client.get(trader.limits_url).json() == NO_LIMITS


@pytest.mark.parametrize(
    "change",
    [
        {"max_position": {"BTCUSDT": "1"}},
        {"max_position": {"BTCUSDT": "1", "ETHUSDT": "1", "DOGEUSDT": "1"}},
        {"max_position": {"BTCUSDT": "0", "ETHUSDT": None}},
        {"max_order_notional": "-1"},
        {"max_order_notional": 5},
        {"daily_loss_limit": "NaN"},
        {"daily_loss": "5"},
    ],
)
def test_invalid_limits_are_refused_and_change_nothing(
    change: dict[str, Any], trader: Trader
) -> None:
    trader.client.put(trader.limits_url, json=SOME_LIMITS)

    assert trader.client.put(trader.limits_url, json={**SOME_LIMITS, **change}).status_code == 422
    assert trader.client.get(trader.limits_url).json() == SOME_LIMITS


@pytest.mark.parametrize("omitted", NO_LIMITS)
def test_update_that_leaves_a_limit_out_is_refused(omitted: str, trader: Trader) -> None:
    body = {name: limit for name, limit in SOME_LIMITS.items() if name != omitted}

    assert trader.client.put(trader.limits_url, json=body).status_code == 422


def test_bot_reads_its_limits_but_cannot_change_them(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    secret = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()["secret"]
    bot = new_client()
    bot.headers["Authorization"] = f"Bearer {secret}"

    assert bot.get(trader.limits_url).json() == NO_LIMITS
    assert bot.put(trader.limits_url, json=SOME_LIMITS).status_code == 403


def test_limits_of_one_account_do_not_touch_another(
    trader: Trader, new_trader: Callable[[str], Trader]
) -> None:
    other = new_trader("other")
    trader.set_limits(max_order_notional="1")

    assert is_rejected(trader, limit_order("BUY", "1"))
    assert not is_rejected(other, limit_order("BUY", "1"))


# Max order notional


def test_order_over_the_max_notional_is_rejected_before_the_venue_sees_it(
    trader: Trader, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    trader.set_limits(max_order_notional="1000")

    assert outcome(trader, limit_order("BUY", "10")) == ("PENDING_SEND", None)
    assert outcome(trader, limit_order("BUY", "10.01")) == (
        "REJECTED",
        "max order notional: 1001 is over the limit of 1000",
    )

    assert len(fake_venue.submitted) == 1
    [rejected] = trader.list(status="REJECTED")
    [event] = [event for event in outbox(database, "orders") if event["order_id"] == rejected["id"]]
    assert (event["status"], event["reason"]) == ("REJECTED", rejected["reason"])
    # On the bus, null would mean that the Venue may hold the Order.
    assert event["acknowledged_at"] is not None


def test_market_order_is_valued_at_mid(trader: Trader, fake_marks: FakeMarks) -> None:
    trader.set_limits(max_order_notional="1000")
    fake_marks.set("BTCUSDT", "200")

    assert not is_rejected(trader, market_order("BUY", "5"))
    assert is_rejected(trader, market_order("BUY", "5.01"))


def test_market_order_is_rejected_while_there_is_no_price_to_value_it_at(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    assert not is_rejected(trader, market_order("BUY", "1"))
    trader.set_limits(max_order_notional="1000")

    assert is_rejected(trader, market_order("BUY", "1"))

    trade(trader, fake_venue, "BUY", "1", "100")

    assert not is_rejected(trader, market_order("BUY", "1"))


def test_sell_priced_below_mid_is_valued_at_mid(trader: Trader, fake_marks: FakeMarks) -> None:
    trader.set_limits(max_order_notional="1000")
    fake_marks.set("BTCUSDT", "100")

    assert is_rejected(trader, limit_order("SELL", "20", "1"))
    assert is_rejected(trader, limit_order("SELL", "9", "200"))
    assert not is_rejected(trader, limit_order("SELL", "10", "1"))


@pytest.mark.parametrize(
    "limits", [{"max_order_notional": "1000"}, {"max_position": {"BTCUSDT": "1000"}}]
)
def test_sell_is_rejected_while_there_is_no_price_to_value_it_at(
    limits: dict[str, Any], trader: Trader
) -> None:
    trader.set_limits(**limits)

    assert is_rejected(trader, limit_order("SELL", "1", "0.00000001"))


# Max position


def test_max_position_values_open_buys_at_their_own_prices_until_there_is_a_mid(
    trader: Trader,
) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})

    assert not is_rejected(trader, limit_order("BUY", "8", "100"))
    assert is_rejected(trader, limit_order("BUY", "80", "10"))
    assert not is_rejected(trader, limit_order("BUY", "20", "10"))


def test_max_position_counts_open_orders_on_the_same_side(
    trader: Trader, fake_marks: FakeMarks
) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    fake_marks.set("BTCUSDT", "100")

    assert not is_rejected(trader, limit_order("BUY", "6"))
    assert outcome(trader, limit_order("BUY", "5")) == (
        "REJECTED",
        "max position: 1100 is over the limit of 1000",
    )
    assert not is_rejected(trader, limit_order("BUY", "4"))
    assert not is_rejected(trader, limit_order("SELL", "10"))
    assert is_rejected(trader, limit_order("SELL", "1"))


def test_max_position_counts_the_filled_position(trader: Trader, fake_venue: FakeVenue) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    ref = trader.place(limit_order("BUY", "8"))

    fake_venue.fill(ref, "3", price="100")
    assert is_rejected(trader, limit_order("BUY", "3"))
    fake_venue.fill(ref, "5", price="100")
    assert is_rejected(trader, limit_order("BUY", "3"))

    assert not is_rejected(trader, limit_order("SELL", "18"))
    assert is_rejected(trader, limit_order("SELL", "1"))


def test_max_position_is_valued_at_mid(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trade(trader, fake_venue, "BUY", "5", "100")
    trader.set_limits(max_position={"BTCUSDT": "1000"})

    fake_marks.set("BTCUSDT", "150")

    assert is_rejected(trader, limit_order("BUY", "2"))
    assert not is_rejected(trader, limit_order("BUY", "1"))


def test_position_over_the_limit_can_still_be_reduced(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    trade(trader, fake_venue, "BUY", "5", "100")
    trader.set_limits(max_position={"BTCUSDT": "100"})

    assert not is_rejected(trader, limit_order("SELL", "5"))


def test_max_position_applies_per_symbol(trader: Trader) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    trader.place(limit_order("BUY", "10"))

    assert is_rejected(trader, limit_order("BUY", "1"))
    assert not is_rejected(trader, limit_order("BUY", "100", symbol="ETHUSDT"))


def cancel_and_confirm(trader: Trader, fake_venue: FakeVenue, ref: VenueOrderRef) -> None:
    trader.cancel(ref)
    assert is_rejected(trader, limit_order("BUY", "8")), "still open until the Venue confirms"
    fake_venue.confirm_cancel(ref)
    fake_venue.confirm_cancel(ref)


def expire(_: Trader, fake_venue: FakeVenue, ref: VenueOrderRef) -> None:
    fake_venue.expire(ref)


@pytest.mark.parametrize("end", [cancel_and_confirm, expire])
def test_ended_order_leaves_only_its_filled_part_in_exposure(
    end: Callable[[Trader, FakeVenue, VenueOrderRef], None], trader: Trader, fake_venue: FakeVenue
) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    ref = trader.place(limit_order("BUY", "10"))
    fake_venue.fill(ref, "2", price="100")

    end(trader, fake_venue, ref)

    assert is_rejected(trader, limit_order("BUY", "8.01"))
    assert not is_rejected(trader, limit_order("BUY", "8"))


def test_orders_rejected_by_the_venue_or_by_a_limit_are_not_in_exposure(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    fake_venue.next_submit_error = VenueRejectedError("insufficient balance")
    trader.place(limit_order("BUY", "10"))
    assert is_rejected(trader, limit_order("BUY", "11"))

    assert not is_rejected(trader, limit_order("BUY", "10"))


def test_fill_delivered_twice_counts_once(trader: Trader, fake_venue: FakeVenue) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    ref = trader.place(limit_order("BUY", "8"))
    fill_id = fake_venue.fill(ref, "4", price="100")
    fake_venue.fill(ref, "4", price="100", fill_id=fill_id)

    assert is_rejected(trader, limit_order("BUY", "3"))
    assert not is_rejected(trader, limit_order("BUY", "2"))


# Daily loss


def test_falling_open_position_trips_the_daily_loss_limit(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, "BUY", "10", "100")

    fake_marks.set("BTCUSDT", "95.01")
    assert not is_rejected(trader, limit_order("BUY", "1"))
    fake_marks.set("BTCUSDT", "95")
    assert outcome(trader, limit_order("BUY", "1")) == (
        "REJECTED",
        "daily loss limit: the loss of 50 has reached the limit of 50",
    )


def test_rising_mid_is_a_loss_on_a_short_position(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, "SELL", "10", "100")

    fake_marks.set("BTCUSDT", "104")
    assert not is_rejected(trader, limit_order("SELL", "1"))
    fake_marks.set("BTCUSDT", "105")
    assert is_rejected(trader, limit_order("SELL", "1"))


def test_daily_loss_adds_realized_and_unrealized_over_every_symbol(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trade(trader, fake_venue, "BUY", "1", "100")
    trade(trader, fake_venue, "SELL", "1", "70")
    trade(trader, fake_venue, "BUY", "1", "100", symbol="ETHUSDT")
    fake_marks.set("BTCUSDT", "70")
    fake_marks.set("ETHUSDT", "80")

    trader.set_limits(daily_loss_limit="50.01")
    assert not is_rejected(trader, limit_order("BUY", "1"))
    trader.set_limits(daily_loss_limit="50")
    assert is_rejected(trader, limit_order("BUY", "1"))


def test_realized_pnl_is_measured_against_average_cost(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    trade(trader, fake_venue, "BUY", "1", "100")
    trade(trader, fake_venue, "BUY", "2", "130")
    # Average cost is 120, so selling at 110 loses 10 each.
    trade(trader, fake_venue, "SELL", "3", "110")

    trader.set_limits(daily_loss_limit="30.01")
    assert not is_rejected(trader, limit_order("BUY", "1"))
    trader.set_limits(daily_loss_limit="30")
    assert is_rejected(trader, limit_order("BUY", "1"))


def test_average_cost_that_does_not_divide_evenly_still_trips_an_exact_limit(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    trade(trader, fake_venue, "BUY", "1", "100")
    trade(trader, fake_venue, "BUY", "2", "101")
    trade(trader, fake_venue, "SELL", "3", "90")
    trader.set_limits(daily_loss_limit="32")

    assert is_rejected(trader, limit_order("BUY", "1"))


def test_sell_through_zero_opens_a_short_at_the_fill_price(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trade(trader, fake_venue, "BUY", "1", "100")
    trade(trader, fake_venue, "SELL", "3", "90")
    fake_marks.set("BTCUSDT", "95")

    # 10 realized on the one bought at 100, and 5 on each of the two sold short at 90.
    trader.set_limits(daily_loss_limit="20.01")
    assert not is_rejected(trader, limit_order("SELL", "1"))
    trader.set_limits(daily_loss_limit="20")
    assert is_rejected(trader, limit_order("SELL", "1"))


@pytest.mark.parametrize(
    ("opened", "closing", "mid"), [("BUY", "SELL", "90"), ("SELL", "BUY", "110")]
)
def test_orders_that_only_shrink_a_position_pass_the_daily_loss_limit(
    opened: str,
    closing: str,
    mid: str,
    trader: Trader,
    fake_venue: FakeVenue,
    fake_marks: FakeMarks,
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, opened, "10", "100")
    fake_marks.set("BTCUSDT", mid)

    assert is_rejected(trader, limit_order(opened, "1"))
    assert is_rejected(trader, limit_order(closing, "11"))
    assert not is_rejected(trader, limit_order(closing, "6"))
    # With 6 already on order, another 5 could turn the position around.
    assert is_rejected(trader, limit_order(closing, "5"))
    assert not is_rejected(trader, limit_order(closing, "4"))


def before_today() -> datetime:
    return start_of_trading_day() - timedelta(milliseconds=1)


@pytest.mark.parametrize(
    ("opened", "opening_mid", "still_allowed", "too_far"),
    [("BUY", "80", "75.01", "75"), ("BUY", "120", "115.01", "115"), ("SELL", "80", "84.99", "85")],
)
def test_position_held_overnight_loses_from_the_mid_at_midnight(
    opened: str,
    opening_mid: str,
    still_allowed: str,
    too_far: str,
    trader: Trader,
    fake_venue: FakeVenue,
    fake_marks: FakeMarks,
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, opened, "10", "100", filled_at=before_today())
    fake_marks.set_opening("BTCUSDT", opening_mid)

    fake_marks.set("BTCUSDT", still_allowed)
    assert not is_rejected(trader, limit_order(opened, "1"))
    fake_marks.set("BTCUSDT", too_far)
    assert is_rejected(trader, limit_order(opened, "1"))


def test_closing_a_position_held_overnight_does_not_change_the_daily_loss(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trade(trader, fake_venue, "BUY", "10", "100", filled_at=before_today())
    fake_marks.set_opening("BTCUSDT", "80")
    fake_marks.set("BTCUSDT", "76")

    def assert_loss_is_40() -> None:
        trader.set_limits(daily_loss_limit="40.01")
        assert not is_rejected(trader, limit_order("BUY", "1"))
        trader.set_limits(daily_loss_limit="40")
        assert is_rejected(trader, limit_order("BUY", "1"))
        trader.set_limits()

    assert_loss_is_40()
    trade(trader, fake_venue, "SELL", "4", "76", filled_at=start_of_trading_day())
    assert_loss_is_40()
    trade(trader, fake_venue, "SELL", "6", "76", filled_at=start_of_trading_day())
    assert_loss_is_40()


def test_position_opened_today_loses_from_its_own_price(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, "BUY", "10", "100", filled_at=start_of_trading_day())
    fake_marks.set_opening("BTCUSDT", "80")

    fake_marks.set("BTCUSDT", "95")

    assert is_rejected(trader, limit_order("BUY", "1"))


def test_unrealized_loss_is_measured_from_average_cost_without_the_mid_at_midnight(
    trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, "BUY", "10", "100", filled_at=before_today())

    fake_marks.set("BTCUSDT", "95")

    assert is_rejected(trader, limit_order("BUY", "1"))


def test_trading_day_starts_at_midnight_in_singapore(trader: Trader, fake_venue: FakeVenue) -> None:
    trader.set_limits(daily_loss_limit="50")
    today = start_of_trading_day()
    yesterday = today - timedelta(milliseconds=1)
    trade(trader, fake_venue, "BUY", "2", "100", filled_at=yesterday)
    trade(trader, fake_venue, "SELL", "2", "40", filled_at=yesterday)

    assert not is_rejected(trader, limit_order("BUY", "1"))

    trade(trader, fake_venue, "BUY", "1", "100", filled_at=today)
    trade(trader, fake_venue, "SELL", "1", "51", filled_at=today)
    assert not is_rejected(trader, limit_order("BUY", "1"))
    trade(trader, fake_venue, "BUY", "1", "100", filled_at=today)
    trade(trader, fake_venue, "SELL", "1", "99", filled_at=today)
    assert is_rejected(trader, limit_order("BUY", "1"))


@pytest.mark.parametrize("held_overnight", ["2", "0"])
def test_fill_reported_a_trading_day_late_does_not_count_today(
    held_overnight: str, trader: Trader, fake_venue: FakeVenue, fake_marks: FakeMarks
) -> None:
    fake_marks.set("BTCUSDT", "100")
    fake_marks.set_opening("BTCUSDT", "100")
    if held_overnight != "0":
        trade(trader, fake_venue, "BUY", held_overnight, "100", filled_at=before_today())
    trade(trader, fake_venue, "BUY", "2", "100", filled_at=start_of_trading_day())

    trade(trader, fake_venue, "SELL", "2", "40", filled_at=before_today())

    trader.set_limits(daily_loss_limit="0.01")
    assert not is_rejected(trader, limit_order("BUY", "1"))


# Idempotency and concurrency


def test_retry_returns_the_same_rejection_even_after_the_limit_is_lifted(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    trader.set_limits(max_order_notional="100")
    first = trader.submit(limit_order("BUY", "2"), key="k")
    trader.set_limits()

    retry = trader.submit(limit_order("BUY", "2"), key="k")

    assert first.json()["status"] == "REJECTED"
    assert (retry.status_code, retry.content) == (first.status_code, first.content)
    assert trader.submit(limit_order("BUY", "1"), key="k").status_code == 409
    assert len(trader.list()) == 1
    assert fake_venue.submitted == []


def test_retry_of_an_accepted_order_counts_it_once_and_is_not_checked_again(
    trader: Trader,
) -> None:
    trader.set_limits(max_position={"BTCUSDT": "1000"})
    first = trader.submit(limit_order("BUY", "6"), key="k")

    retry = trader.submit(limit_order("BUY", "6"), key="k")

    assert (retry.status_code, retry.content) == (first.status_code, first.content)
    assert not is_rejected(trader, limit_order("BUY", "4"))


def test_concurrent_orders_cannot_together_break_a_limit(
    trader: Trader, new_client: Callable[[], TestClient], fake_venue: FakeVenue
) -> None:
    submits = 12
    trader.set_limits(max_position={"BTCUSDT": "500"})
    clients = [new_client() for _ in range(submits)]
    for client in clients:
        client.cookies.update(trader.client.cookies)
    barrier = Barrier(submits)

    def submit(client: TestClient) -> str:
        barrier.wait(TIMEOUT_SECONDS)
        return outcome(Trader(client, trader.account_id), limit_order("BUY", "1"))[0]

    with ThreadPoolExecutor(submits) as threads:
        statuses = list(threads.map(submit, clients))

    assert sorted(statuses) == ["PENDING_SEND"] * 5 + ["REJECTED"] * (submits - 5)
    assert len(fake_venue.submitted) == 5


def test_exposure_survives_a_gateway_restart(
    start_gateway: Callable[[], Any],
    create_user: Callable[..., None],
    fake_venue: FakeVenue,
) -> None:
    create_user("justin")

    def sign_in(new: Callable[[], TestClient]) -> TestClient:
        client = new()
        client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
        return client

    with start_gateway() as new:
        client = sign_in(new)
        account_id = client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
        trader = Trader(client, account_id)
        trader.set_limits(max_position={"BTCUSDT": "1000"})
        ref = trader.place(limit_order("BUY", "6"))
    fake_venue.fill(ref, "6", price="100")  # While no gateway runs.

    with start_gateway() as new:
        trader = Trader(sign_in(new), account_id)
        assert is_rejected(trader, limit_order("BUY", "5"))
        assert not is_rejected(trader, limit_order("BUY", "4"))


def test_position_is_marked_to_the_last_fill_price_while_there_is_no_mid(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    trader.set_limits(daily_loss_limit="50")
    trade(trader, fake_venue, "BUY", "10", "100")
    trade(trader, fake_venue, "BUY", "1", "90")

    assert is_rejected(trader, limit_order("BUY", "1"))


def test_rejected_order_needs_a_connected_venue_like_any_other(
    trader: Trader, database: GatewayDatabaseUrls
) -> None:
    trader.set_limits(max_order_notional="1")
    app = create_app(GatewaySettings(database_url=database.app, master_key=MASTER_KEY))
    with TestClient(app, base_url="https://gateway.test") as client:
        client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
        assert Trader(client, trader.account_id).submit(key="k").status_code == 503

    with psycopg.connect(database.owner) as connection:
        assert connection.execute("SELECT count(*) FROM orders").fetchone() == (0,)
