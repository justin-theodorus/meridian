import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from prometheus_client import REGISTRY

from meridian.gateway import GatewaySettings, create_app
from meridian.gateway.venue import (
    OrderType,
    Side,
    Symbol,
    TimeInForce,
    VenueOrder,
    VenueOrderRef,
    VenueRejectedError,
)

from .conftest import MASTER_KEY, PASSWORD, GatewayDatabaseUrls
from .fake_venue import TIMEOUT_SECONDS, FakeVenue
from .trader import LIMIT_BUY, MARKET_SELL, Trader


def test_submit_saves_the_order_and_places_it_at_the_venue(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    response = trader.submit()

    assert response.status_code == 201
    submitted = response.json()
    assert submitted == {
        **LIMIT_BUY,
        "id": submitted["id"],
        "time_in_force": "GTC",
        "filled_quantity": "0",
        "status": "PENDING_SEND",
        "reason": None,
        "created_at": submitted["created_at"],
        "updated_at": submitted["created_at"],
    }
    assert fake_venue.submitted == [
        VenueOrder(
            ref=trader.ref(submitted["id"]),
            symbol=Symbol.BTCUSDT,
            side=Side.BUY,
            type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            price=Decimal(60000),
            quantity=Decimal("1.5"),
        )
    ]
    [listed] = trader.list()
    assert listed == {**submitted, "status": "ACCEPTED", "updated_at": listed["updated_at"]}


def test_market_order_has_no_price_and_is_always_ioc(trader: Trader) -> None:
    order = trader.submit(MARKET_SELL).json()

    assert (order["price"], order["time_in_force"]) == (None, "IOC")


def test_bot_submits_lists_and_cancels_with_its_api_key(
    trader: Trader, new_client: Callable[[], TestClient]
) -> None:
    secret = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys").json()["secret"]
    client = new_client()
    client.headers["Authorization"] = f"Bearer {secret}"
    bot = Trader(client, trader.account_id)

    ref = bot.place()

    assert bot.cancel(ref).status_code == 202
    assert [order["id"] for order in bot.list()] == [ref.venue_client_order_id]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Idempotency-Key": ""},
        {"Idempotency-Key": "has a space"},
        {"Idempotency-Key": "k" * 256},
    ],
)
def test_submit_without_a_usable_idempotency_key_is_refused(
    headers: dict[str, str], trader: Trader, fake_venue: FakeVenue
) -> None:
    response = trader.client.post(trader.orders_url, json=LIMIT_BUY, headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["header", "Idempotency-Key"]
    assert trader.list() == []
    assert fake_venue.submitted == []


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "DOGEUSDT"},
        {"side": "HOLD"},
        {"price": None},
        {"type": "MARKET"},
        {"type": "MARKET", "price": None, "time_in_force": "GTC"},
        {"quantity": "0"},
        {"quantity": "-1"},
        {"quantity": "NaN"},
        {"quantity": "1e3"},
        {"quantity": 1.5},
        {"quantity": "0.000000001"},
        {"quantity": "10000000000000"},
        {"extra": 1},
    ],
)
def test_invalid_order_is_refused_and_leaves_its_key_unused(
    change: dict[str, Any], trader: Trader, fake_venue: FakeVenue
) -> None:
    assert trader.submit({**LIMIT_BUY, **change}, key="k").status_code == 422
    assert trader.list() == []
    assert trader.submit(key="k").status_code == 201
    assert len(fake_venue.submitted) == 1


def test_retry_returns_the_identical_answer_even_after_the_order_moved_on(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    first = trader.submit(key="k")
    fake_venue.fill(trader.ref(first.json()["id"]), "1.5")

    retry = trader.submit(key="k")

    assert (retry.status_code, retry.content) == (first.status_code, first.content)
    assert retry.headers["content-type"] == first.headers["content-type"]
    assert [order["status"] for order in trader.list()] == ["FILLED"]
    assert len(fake_venue.submitted) == 1


def test_retry_of_an_order_the_venue_rejected_does_not_place_it_again(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.next_submit_error = VenueRejectedError("insufficient balance")
    first = trader.submit(key="k")

    retry = trader.submit(key="k")

    assert (retry.status_code, retry.content) == (first.status_code, first.content)
    [order] = trader.list()
    assert (order["status"], order["reason"]) == ("REJECTED", "insufficient balance")
    assert len(fake_venue.submitted) == 1


def test_same_body_written_differently_is_still_a_retry(trader: Trader) -> None:
    first = trader.submit(key="k")
    rewritten = {**dict(reversed(LIMIT_BUY.items())), "price": "60000.00"}

    assert trader.submit(rewritten, key="k").content == first.content


@pytest.mark.parametrize("change", [{"quantity": "1.6"}, {"side": "SELL"}, {"symbol": "ETHUSDT"}])
def test_used_key_with_a_different_body_conflicts(
    change: dict[str, Any], trader: Trader, fake_venue: FakeVenue
) -> None:
    trader.submit(key="k")

    assert trader.submit({**LIMIT_BUY, **change}, key="k").status_code == 409
    assert len(trader.list()) == len(fake_venue.submitted) == 1


def test_key_is_unique_per_account_only(trader: Trader) -> None:
    second_account = trader.client.post("/v1/accounts", json={"venue": "simulator"}).json()["id"]
    second = Trader(trader.client, second_account)

    first_order = trader.submit(key="k").json()
    second_order = second.submit(MARKET_SELL, key="k").json()

    assert first_order["id"] != second_order["id"]
    assert [order["id"] for order in second.list()] == [second_order["id"]]


def test_concurrent_duplicate_submits_create_exactly_one_order(
    trader: Trader, new_client: Callable[[], TestClient], fake_venue: FakeVenue
) -> None:
    submits = 8
    clients = [new_client() for _ in range(submits)]
    for client in clients:
        client.cookies.update(trader.client.cookies)
    barrier = Barrier(submits)

    def submit(client: TestClient) -> Response:
        barrier.wait(TIMEOUT_SECONDS)
        return Trader(client, trader.account_id).submit(key="k")

    with ThreadPoolExecutor(submits) as threads:
        responses = list(threads.map(submit, clients))

    assert {response.status_code for response in responses} == {201}
    assert len({response.content for response in responses}) == 1
    assert len(trader.list()) == len(fake_venue.submitted) == 1


def test_list_filters_by_status_and_symbol_newest_first(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    btc_filled = trader.place()
    fake_venue.fill(btc_filled, "1.5")
    btc_open = trader.place()
    eth_open = trader.place(MARKET_SELL)

    def listed(**filters: Any) -> list[str]:
        return [order["id"] for order in trader.list(**filters)]

    def ids(*refs: VenueOrderRef) -> list[str]:
        return [ref.venue_client_order_id for ref in refs]

    assert listed() == ids(eth_open, btc_open, btc_filled)
    assert listed(status="ACCEPTED") == ids(eth_open, btc_open)
    assert listed(status=["ACCEPTED", "FILLED"], symbol="BTCUSDT") == ids(btc_open, btc_filled)
    assert listed(status="FILLED", symbol="ETHUSDT") == []


def test_list_pages_through_older_orders(trader: Trader) -> None:
    ids = [trader.place().venue_client_order_id for _ in range(3)]

    first_page = [order["id"] for order in trader.list(limit=2)]
    second_page = [order["id"] for order in trader.list(limit=2, before=first_page[-1])]

    assert first_page == [ids[2], ids[1]]
    assert second_page == [ids[0]]


@pytest.mark.parametrize("filters", [{"status": "OPEN"}, {"symbol": "DOGEUSDT"}, {"limit": 501}])
def test_list_refuses_unknown_filters(filters: dict[str, Any], trader: Trader) -> None:
    assert trader.client.get(trader.orders_url, params=filters).status_code == 422


def test_cancel_is_pending_until_the_venue_confirms_it(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = trader.place()

    response = trader.cancel(ref)

    assert (response.status_code, response.json()["status"]) == (202, "PENDING_CANCEL")
    assert fake_venue.cancel_requests == [ref]
    assert trader.order(ref) == response.json()

    fake_venue.confirm_cancel(ref)
    fake_venue.confirm_cancel(ref)

    assert trader.progress(ref) == ("CANCELED", "0")


def test_failed_cancel_request_can_be_repeated(trader: Trader, fake_venue: FakeVenue) -> None:
    ref = trader.place()
    fake_venue.next_cancel_error = ConnectionError("venue unreachable")
    trader.cancel(ref)

    assert trader.cancel(ref).status_code == 202
    assert fake_venue.cancel_requests == [ref, ref]


def test_fill_that_overtakes_the_acknowledgement_is_kept(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.hold_acknowledgements()
    with ThreadPoolExecutor(1) as thread:
        submit = thread.submit(trader.place)
        try:
            assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
            fake_venue.fill(fake_venue.submitted[0].ref, "0.5")
        finally:
            fake_venue.release_acknowledgements()
        ref = submit.result(TIMEOUT_SECONDS)

    assert trader.progress(ref) == ("PARTIALLY_FILLED", "0.5")


def test_unknown_send_outcome_leaves_the_order_pending(
    trader: Trader, fake_venue: FakeVenue, caplog: pytest.LogCaptureFixture
) -> None:
    fake_venue.next_submit_error = ConnectionError("venue unreachable")

    ref = trader.place()

    assert trader.progress(ref) == ("PENDING_SEND", "0")
    assert "outcome of its send is unknown" in caplog.text


def test_cancel_ends_an_order_that_never_reached_the_venue(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.next_submit_error = ConnectionError("venue unreachable")
    lost = trader.place()

    assert trader.cancel(lost).status_code == 202

    assert trader.progress(lost) == ("CANCELED", "0")
    assert fake_venue.placed == []


def test_cancel_can_be_repeated_until_the_venue_answers_the_lookup(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.next_submit_error = ConnectionError("venue unreachable")
    lost = trader.place()
    fake_venue.next_lookup_error = ConnectionError("venue unreachable")
    trader.cancel(lost)
    assert trader.progress(lost) == ("PENDING_CANCEL", "0")

    trader.cancel(lost)

    assert trader.progress(lost) == ("CANCELED", "0")


def is_acknowledged(database: GatewayDatabaseUrls, ref: VenueOrderRef) -> bool:
    """Not in the API: what send recovery reads to find Orders the Venue may not hold."""
    with psycopg.connect(database.owner) as connection:
        row = connection.execute(
            "SELECT acknowledged_at IS NOT NULL FROM orders WHERE venue_client_order_id = %s",
            (ref.venue_client_order_id,),
        ).fetchone()
    assert row is not None
    return bool(row[0])


@pytest.mark.parametrize("error", [None, ConnectionError("venue unreachable")])
def test_cancel_mid_send_is_repeated_and_remembers_whether_the_venue_acknowledged(
    error: Exception | None,
    trader: Trader,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
) -> None:
    fake_venue.hold_acknowledgements()
    fake_venue.next_submit_error = error
    with ThreadPoolExecutor(1) as thread:
        submit = thread.submit(trader.place)
        try:
            assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
            ref = fake_venue.submitted[0].ref
            trader.cancel(ref)
            before = is_acknowledged(database, ref)
        finally:
            fake_venue.release_acknowledgements()
        submit.result(TIMEOUT_SECONDS)

    assert fake_venue.cancel_requests == [ref, ref]
    assert trader.progress(ref) == ("PENDING_CANCEL", "0")
    assert (before, is_acknowledged(database, ref)) == (False, error is None)


def test_order_to_ack_leaves_out_a_cancel_requested_mid_send(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def measured() -> float:
        labels = {"venue": "simulator"}
        return REGISTRY.get_sample_value("meridian_order_to_ack_seconds_count", labels) or 0

    before = measured()
    measured_at_cancels: list[float] = []

    async def cancel(ref: VenueOrderRef, symbol: Symbol) -> None:
        measured_at_cancels.append(measured() - before)

    monkeypatch.setattr(fake_venue, "cancel", cancel)
    fake_venue.hold_acknowledgements()
    with ThreadPoolExecutor(1) as thread:
        submit = thread.submit(trader.place)
        try:
            assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
            trader.cancel(fake_venue.submitted[0].ref)
        finally:
            fake_venue.release_acknowledgements()
        submit.result(TIMEOUT_SECONDS)

    assert measured_at_cancels == [0, 1]


def test_venue_that_never_answers_does_not_hold_the_order_forever(
    trader: Trader,
    fake_venue: FakeVenue,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.VENUE_TIMEOUT_SECONDS", 0.01)
    fake_venue.hold_acknowledgements()

    ref = trader.place()

    assert trader.progress(ref) == ("PENDING_SEND", "0")
    assert "outcome of its send is unknown" in caplog.text


def test_venue_answers_are_saved_once_the_database_is_back(
    trader: Trader,
    fake_venue: FakeVenue,
    monkeypatch: pytest.MonkeyPatch,
    database: GatewayDatabaseUrls,
) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)
    fake_venue.hold_acknowledgements()
    fake_venue.next_submit_error = VenueRejectedError("insufficient balance")
    with ThreadPoolExecutor(1) as thread:
        submit = thread.submit(trader.place)
        try:
            assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
            with psycopg.connect(database.owner, autocommit=True) as connection:
                connection.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE usename = 'gateway_app' AND datname = current_database()"
                )
        finally:
            fake_venue.release_acknowledgements()
        ref = submit.result(TIMEOUT_SECONDS)

    assert trader.progress(ref) == ("REJECTED", "0")


def test_partial_fills_add_up_to_a_filled_order(trader: Trader, fake_venue: FakeVenue) -> None:
    ref = trader.place()

    fake_venue.fill(ref, "0.5")
    after_first = trader.progress(ref)
    fake_venue.fill(ref, "0.25")
    after_second = trader.progress(ref)
    fake_venue.fill(ref, "0.75")

    assert after_first == ("PARTIALLY_FILLED", "0.5")
    assert after_second == ("PARTIALLY_FILLED", "0.75")
    assert trader.progress(ref) == ("FILLED", "1.5")


def test_fill_delivered_twice_counts_once(trader: Trader, fake_venue: FakeVenue) -> None:
    ref = trader.place()

    fill_id = fake_venue.fill(ref, "0.75")
    fake_venue.fill(ref, "0.75", fill_id=fill_id)

    assert trader.progress(ref) == ("PARTIALLY_FILLED", "0.75")


def test_fill_id_reused_for_another_order_is_logged_and_not_counted(
    trader: Trader, fake_venue: FakeVenue, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = trader.place(), trader.place()

    fill_id = fake_venue.fill(first, "0.5")
    fake_venue.fill(second, "0.5", fill_id=fill_id)

    assert trader.progress(second) == ("ACCEPTED", "0")
    assert "belongs to another Order" in caplog.text


def test_order_can_still_fill_while_its_cancel_is_pending(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = trader.place()
    trader.cancel(ref)

    fake_venue.fill(ref, "0.5")
    after_partial = trader.progress(ref)
    fake_venue.fill(ref, "1")

    assert after_partial == ("PENDING_CANCEL", "0.5")
    assert trader.progress(ref) == ("FILLED", "1.5")


def test_ioc_remainder_expires_and_a_venue_cancel_keeps_its_reason(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ioc = trader.place({**LIMIT_BUY, "time_in_force": "IOC"})
    resting = trader.place()

    fake_venue.fill(ioc, "0.5")
    fake_venue.expire(ioc)
    fake_venue.confirm_cancel(resting, reason="symbol halted")

    assert trader.progress(ioc) == ("EXPIRED", "0.5")
    assert trader.progress(resting) == ("CANCELED", "0")
    assert trader.order(resting)["reason"] == "symbol halted"


def end_filled(trader: Trader, venue: FakeVenue) -> VenueOrderRef:
    ref = trader.place()
    venue.fill(ref, "1.5")
    return ref


def end_canceled(trader: Trader, venue: FakeVenue) -> VenueOrderRef:
    ref = trader.place()
    venue.confirm_cancel(ref)
    return ref


def end_expired(trader: Trader, venue: FakeVenue) -> VenueOrderRef:
    ref = trader.place({**LIMIT_BUY, "time_in_force": "IOC"})
    venue.expire(ref)
    return ref


def end_rejected(trader: Trader, venue: FakeVenue) -> VenueOrderRef:
    venue.next_submit_error = VenueRejectedError("insufficient balance")
    return trader.place()


@pytest.mark.parametrize("end", [end_filled, end_canceled, end_expired, end_rejected])
def test_final_order_refuses_and_logs_every_transition(
    end: Callable[[Trader, FakeVenue], VenueOrderRef],
    trader: Trader,
    fake_venue: FakeVenue,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ref = end(trader, fake_venue)
    before = trader.order(ref)
    caplog.clear()

    canceled = trader.cancel(ref)
    fake_venue.fill(ref, "0.5")
    (fake_venue.confirm_cancel if before["status"] == "EXPIRED" else fake_venue.expire)(ref)

    assert canceled.status_code == 409
    assert before["status"] in canceled.json()["detail"]
    assert trader.order(ref) == before
    assert fake_venue.cancel_requests == []
    refusals = [
        record.getMessage()
        for record in caplog.records
        if "Illegal transition rejected" in record.getMessage()
    ]
    assert len(refusals) == 3
    assert all(
        f"{ref.venue_client_order_id} cannot go from {before['status']}" in r for r in refusals
    )


def test_updates_that_make_no_sense_are_logged_and_do_not_stop_later_ones(
    trader: Trader, fake_venue: FakeVenue, caplog: pytest.LogCaptureFixture
) -> None:
    ref = trader.place()

    fake_venue.fill(ref, "1.6")
    fake_venue.fill(trader.ref(str(uuid4())), "1")

    assert trader.progress(ref) == ("ACCEPTED", "0")
    assert "Dropped what the Venue reported" in caplog.text
    assert "unknown Order" in caplog.text
    fake_venue.fill(ref, "1.5")
    assert trader.progress(ref) == ("FILLED", "1.5")


def test_a_venue_that_does_not_answer_a_cancel_holds_up_none_of_its_updates(
    trader: Trader, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    canceling, other = trader.place(), trader.place()
    # As left by a cancel during a send whose answer was lost.
    with psycopg.connect(database.owner) as connection:
        connection.execute(
            "UPDATE orders SET status = 'PENDING_CANCEL', acknowledged_at = NULL WHERE id = %s",
            (canceling.venue_client_order_id,),
        )
    fake_venue.is_next_cancel_unanswered = True
    started = time.monotonic()

    fake_venue.accept(canceling)
    fake_venue.fill(other, "1.5")

    assert time.monotonic() - started < 5
    assert trader.progress(other) == ("FILLED", "1.5")
    fake_venue.wait_for_cancel()
    assert fake_venue.cancel_requests == [canceling]


def test_gateway_reconnects_to_a_broken_update_stream(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)
    ref = trader.place()
    fake_venue.next_updates_error = ConnectionError("stream broke")

    fake_venue.fill(ref, "0.5")
    fake_venue.fill(ref, "1")

    assert trader.progress(ref) == ("FILLED", "1.5")


def test_unknown_order_cannot_be_canceled(trader: Trader) -> None:
    assert trader.cancel(trader.ref(str(uuid4()))).status_code == 404


def test_unconnected_venue_refuses_submits_and_cancels_without_changing_anything(
    trader: Trader, database: GatewayDatabaseUrls
) -> None:
    ref = trader.place()
    unconnected = create_app(GatewaySettings(database_url=database.app, master_key=MASTER_KEY))
    with TestClient(unconnected, base_url="https://gateway.test") as client:
        client.post("/v1/sessions", json={"username": "justin", "password": PASSWORD})
        cut_off = Trader(client, trader.account_id)
        assert cut_off.submit(key="k").status_code == 503
        assert cut_off.cancel(ref).status_code == 503

    assert [order["status"] for order in trader.list()] == ["ACCEPTED"]
    assert trader.submit(key="k").status_code == 201


def test_user_cannot_reach_another_users_orders(
    trader: Trader, new_trader: Callable[[str], Trader], fake_venue: FakeVenue
) -> None:
    ref = trader.place()
    bob = new_trader("bob")
    bob_on_justins_account = Trader(bob.client, trader.account_id)

    assert bob_on_justins_account.submit().status_code == 404
    assert bob_on_justins_account.cancel(ref).status_code == 404
    assert bob.client.get(trader.orders_url).status_code == 404
    assert bob.cancel(ref).status_code == 404
    assert bob.list(before=ref.venue_client_order_id) == bob.list() == []
    assert trader.progress(ref) == ("ACCEPTED", "0")
    assert len(fake_venue.submitted) == 1


def test_order_queries_without_an_account_filter_touch_only_the_scoped_account(
    trader: Trader,
    new_trader: Callable[[str], Trader],
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
) -> None:
    bob = new_trader("bob")
    for owner in (trader, bob):
        fake_venue.fill(owner.place(), "0.5")

    with psycopg.connect(database.app) as connection:
        connection.execute("SELECT set_config('meridian.account_id', %s, true)", (bob.account_id,))
        orders = connection.execute("SELECT account_id::text FROM orders").fetchall()
        fills = connection.execute("SELECT account_id::text FROM fills").fetchall()

    assert orders == fills == [(bob.account_id,)]


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM orders",
        "UPDATE orders SET idempotency_key = 'other'",
        "UPDATE orders SET response_body = 'other'",
        "DELETE FROM fills",
        "UPDATE fills SET quantity = 1",
    ],
)
def test_gateway_role_cannot_free_a_used_key_or_rewrite_a_fill(
    statement: str, database: GatewayDatabaseUrls
) -> None:
    with (
        psycopg.connect(database.app) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute(statement.encode())


def test_every_order_endpoint_requires_authentication(
    new_client: Callable[[], TestClient],
) -> None:
    stranger = Trader(new_client(), str(uuid4()))

    responses = [
        stranger.submit(),
        stranger.client.get(stranger.orders_url),
        stranger.cancel(stranger.ref(str(uuid4()))),
    ]

    assert [response.status_code for response in responses] == [401] * 3
