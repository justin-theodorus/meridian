"""Send recovery: every test stops a gateway part way through a send, then starts another."""

import time
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from meridian.gateway.venue import VenueOrder, VenueOrderRef, VenueRejectedError

from .conftest import GatewayDatabaseUrls, RunGateway
from .fake_venue import TIMEOUT_SECONDS, DuplicateOrderError, FakeVenue
from .killed_gateway import KillPoint, submit_and_kill
from .saved_events import outbox
from .trader import LIMIT_BUY, MARKET_SELL, Trader


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)


def wait_for_status(trader: Trader, ref: VenueOrderRef, status: str) -> None:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while (current := trader.progress(ref)[0]) != status:
        assert time.monotonic() < deadline, f"still {current}, not {status}"
        time.sleep(0.01)


def submit_and_lose(
    trader: Trader, venue: FakeVenue, body: dict[str, Any] | None = None
) -> VenueOrder:
    """Submit an Order that never reaches the Venue, which the gateway cannot know."""
    venue.next_submit_error = ConnectionError("venue unreachable")
    trader.place(body)
    return venue.submitted[-1]


def make_older(database: GatewayDatabaseUrls, seconds: float) -> None:
    with psycopg.connect(database.owner) as connection:
        connection.execute(
            "UPDATE orders SET created_at = created_at - %s", (timedelta(seconds=seconds),)
        )


def cancel_unanswered(trader: Trader, venue: FakeVenue, order: VenueOrder) -> None:
    """Cancel an Order while the Venue cannot say whether it has it, so that recovery must ask."""
    venue.next_lookup_error = ConnectionError("venue unreachable")
    trader.cancel(order.ref)


def test_order_committed_by_a_gateway_killed_before_the_send_is_placed_once(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        pass
    assert submit_and_kill(database.app, trader, KillPoint.BEFORE_SEND, key="k") is None

    with run_gateway() as [trader]:
        retry = trader.submit(key="k")
        ref = trader.ref(retry.json()["id"])
        wait_for_status(trader, ref, "ACCEPTED")
        assert len(trader.list()) == 1

    assert (retry.status_code, retry.json()["status"]) == (201, "PENDING_SEND")
    assert [order.ref for order in fake_venue.placed] == [ref]
    assert fake_venue.submitted == fake_venue.placed


@pytest.mark.parametrize(
    ("filled", "status"), [("0", "ACCEPTED"), ("0.5", "PARTIALLY_FILLED"), ("1.5", "FILLED")]
)
def test_order_sent_by_a_gateway_killed_before_the_acknowledgement_is_not_resent(
    filled: str,
    status: str,
    run_gateway: RunGateway,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
) -> None:
    with run_gateway() as [trader]:
        pass
    sent = submit_and_kill(database.app, trader, KillPoint.BEFORE_ACKNOWLEDGEMENT, key="k")
    assert sent is not None
    fake_venue.place(sent)
    if filled != "0":
        fake_venue.fill(sent.ref, filled)
    # Recovered after the first, so once it is placed the first has been dealt with.
    submit_and_kill(database.app, trader, KillPoint.BEFORE_SEND, key="later")

    with run_gateway() as [trader]:
        later = trader.ref(trader.submit(key="later").json()["id"])
        wait_for_status(trader, later, "ACCEPTED")
        wait_for_status(trader, sent.ref, status)
        assert trader.progress(sent.ref) == (status, filled)

    assert [order.ref for order in fake_venue.submitted] == [later]
    assert [order.ref for order in fake_venue.placed] == [sent.ref, later]


@pytest.mark.parametrize(("is_lookup_working", "placements"), [(True, 1), (False, 2)])
def test_only_the_lookup_keeps_a_filled_order_from_being_placed_twice(
    is_lookup_working: bool,
    placements: int,
    run_gateway: RunGateway,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with run_gateway() as [trader]:
        pass
    sent = submit_and_kill(database.app, trader, KillPoint.BEFORE_ACKNOWLEDGEMENT, key="k")
    assert sent is not None
    fake_venue.place(sent)
    with pytest.raises(DuplicateOrderError):
        fake_venue.place(sent)
    fake_venue.fill(sent.ref, "1.5")
    fake_venue.disconnect()  # Loses the fill, which could tell the gateway the Order was placed.

    async def find_nothing(_: VenueOrder) -> bool:
        return False

    if not is_lookup_working:
        monkeypatch.setattr(fake_venue, "has_order", find_nothing)
    with run_gateway() as [trader]:
        wait_for_status(trader, sent.ref, "ACCEPTED")

    assert fake_venue.placed == [sent] * placements


def test_every_resend_is_identical_and_follows_its_own_lookup(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
    fake_venue.next_submit_error = ConnectionError("venue unreachable")

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "ACCEPTED")

    assert fake_venue.submitted == [order] * 3
    assert fake_venue.lookups == [order.ref] * 2
    assert fake_venue.placed == [order]


def test_failed_lookup_is_repeated_and_never_taken_for_not_found(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
    fake_venue.place(order)
    fake_venue.next_lookup_error = ConnectionError("venue unreachable")

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "ACCEPTED")

    assert fake_venue.lookups == [order.ref] * 2
    assert fake_venue.submitted == fake_venue.placed == [order]


def test_order_that_cannot_be_looked_up_does_not_hold_up_the_others(
    run_gateway: RunGateway, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 3600)
    with run_gateway() as [trader]:
        stuck = submit_and_lose(trader, fake_venue)
        order = submit_and_lose(trader, fake_venue)
    fake_venue.next_lookup_error = ConnectionError("venue unreachable")

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "ACCEPTED")
        assert trader.progress(stuck.ref) == ("PENDING_SEND", "0")


def test_resend_the_venue_refuses_rejects_the_order(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
    fake_venue.next_submit_error = VenueRejectedError("insufficient balance")

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "REJECTED")
        assert trader.order(order.ref)["reason"] == "insufficient balance"


def test_market_order_that_is_too_old_ends_instead_of_being_sent(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue, MARKET_SELL)
    make_older(database, 10)

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "CANCELED")
        assert trader.order(order.ref)["reason"] == "market Order too old to send"

    assert fake_venue.lookups == [order.ref]
    assert fake_venue.submitted == [order]
    assert announced(database, order.ref) == [("PENDING_SEND", False), ("CANCELED", True)]
    with psycopg.connect(database.owner) as connection:
        row = connection.execute("SELECT open_buy_qty, open_sell_qty FROM exposures").fetchone()
    assert row == (0, 0)


def test_market_order_that_is_young_enough_is_still_sent(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue, MARKET_SELL)

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "ACCEPTED")

    assert fake_venue.placed == [order]


@pytest.mark.parametrize("time_in_force", ["GTC", "IOC"])
def test_limit_order_is_sent_however_old_it_is(
    time_in_force: str,
    run_gateway: RunGateway,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
) -> None:
    with run_gateway() as [trader]:
        body = {**LIMIT_BUY, "time_in_force": time_in_force}
        order = submit_and_lose(trader, fake_venue, body)
    make_older(database, 86400)

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "ACCEPTED")

    assert fake_venue.placed == [order]


def test_old_market_order_that_the_venue_has_is_never_ended_by_recovery(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue, MARKET_SELL)
    fake_venue.place(order)
    make_older(database, 86400)

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "ACCEPTED")

    assert fake_venue.submitted == [order]


def test_order_canceled_before_it_was_placed_is_never_sent(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
        cancel_unanswered(trader, fake_venue, order)

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "CANCELED")
        assert trader.order(order.ref)["reason"] == "canceled before it was placed"

    assert fake_venue.submitted == [order]
    assert fake_venue.placed == []


def test_cancel_of_an_order_the_venue_turns_out_to_hold_is_passed_on(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
        cancel_unanswered(trader, fake_venue, order)
        later = submit_and_lose(trader, fake_venue)
    fake_venue.place(order)
    fake_venue.cancel_requests.clear()

    with run_gateway() as [trader]:
        wait_for_status(trader, later.ref, "ACCEPTED")
        assert fake_venue.cancel_requests == [order.ref]
        assert trader.progress(order.ref) == ("PENDING_CANCEL", "0")
        fake_venue.confirm_cancel(order.ref)
        assert trader.progress(order.ref) == ("CANCELED", "0")

    assert fake_venue.placed == [order, later]


def test_restart_recovers_every_account_and_leaves_settled_orders_alone(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway("alice", "bob") as [alice, bob]:
        alice.place()
        alice.cancel(alice.place())
        fake_venue.next_submit_error = VenueRejectedError("insufficient balance")
        bob.place()
        alices = submit_and_lose(alice, fake_venue)
        bobs = submit_and_lose(bob, fake_venue)

    with run_gateway("alice", "bob") as [alice, bob]:
        wait_for_status(alice, alices.ref, "ACCEPTED")
        wait_for_status(bob, bobs.ref, "ACCEPTED")

    assert sorted(fake_venue.lookups, key=str) == sorted([alices.ref, bobs.ref], key=str)

    with run_gateway("alice"):
        pass
    assert len(fake_venue.lookups) == 2


def test_only_the_gateway_may_ask_which_accounts_need_recovery(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        submit_and_lose(trader, fake_venue)
    query = "SELECT account_id::text, venue FROM accounts_with_unacknowledged_orders()"

    with psycopg.connect(database.app) as connection:
        assert connection.execute(query).fetchall() == [(trader.account_id, "simulator")]
        assert connection.execute("SELECT * FROM orders").fetchall() == []
    with (
        psycopg.connect(database.operator) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute(query)


def announced(database: GatewayDatabaseUrls, ref: VenueOrderRef) -> list[tuple[str, bool]]:
    """Each event of the Order: its status, and whether the outcome of its send was known."""
    return [
        (event["status"], event["acknowledged_at"] is not None)
        for event in outbox(database, "orders")
        if event["order_id"] == ref.venue_client_order_id
    ]


def test_every_change_made_by_recovery_is_announced(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        held, held_and_canceled, resent, canceled = (
            submit_and_lose(trader, fake_venue) for _ in range(4)
        )
        cancel_unanswered(trader, fake_venue, held_and_canceled)
        cancel_unanswered(trader, fake_venue, canceled)
    fake_venue.place(held)
    fake_venue.place(held_and_canceled)

    with run_gateway() as [trader]:
        wait_for_status(trader, canceled.ref, "CANCELED")
        wait_for_status(trader, resent.ref, "ACCEPTED")

    unknown = ("PENDING_SEND", False)
    assert announced(database, held.ref) == [unknown, ("ACCEPTED", True)]
    assert announced(database, held_and_canceled.ref) == [
        unknown,
        ("PENDING_CANCEL", False),
        ("PENDING_CANCEL", True),
    ]
    assert announced(database, resent.ref) == [unknown, ("ACCEPTED", True)]
    assert announced(database, canceled.ref) == [
        unknown,
        ("PENDING_CANCEL", False),
        ("CANCELED", True),
    ]


def test_resend_the_venue_refuses_is_announced(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
    fake_venue.next_submit_error = VenueRejectedError("insufficient balance")

    with run_gateway() as [trader]:
        wait_for_status(trader, order.ref, "REJECTED")

    assert announced(database, order.ref) == [("PENDING_SEND", False), ("REJECTED", True)]


def test_recovery_saves_no_change_that_it_cannot_announce(
    run_gateway: RunGateway, fake_venue: FakeVenue, database: GatewayDatabaseUrls
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
        cancel_unanswered(trader, fake_venue, order)
    fake_venue.lookups.clear()
    with psycopg.connect(database.owner) as connection:
        connection.execute("REVOKE INSERT ON outbox FROM gateway_app")

    with run_gateway() as [trader]:
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while len(fake_venue.lookups) < 2:
            assert time.monotonic() < deadline, "recovery did not try again"
            time.sleep(0.01)
        assert trader.progress(order.ref) == ("PENDING_CANCEL", "0")
        with psycopg.connect(database.owner) as connection:
            connection.execute("GRANT INSERT ON outbox TO gateway_app")
        wait_for_status(trader, order.ref, "CANCELED")

    assert announced(database, order.ref)[2:] == [("CANCELED", True)]
