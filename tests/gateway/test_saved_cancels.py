"""A cancel that was saved is passed on until its Order ends, whatever fails on the way."""

import asyncio
import time
from collections.abc import Callable
from uuid import uuid4

import psycopg
import pytest

from meridian.gateway._saved_cancels import (
    FIRST_REPEAT_SECONDS,
    LONGEST_REPEAT_SECONDS,
    UNKNOWN_ANSWERS,
    SavedCancels,
)
from meridian.gateway.database import Connection
from meridian.gateway.venue import Symbol, UnknownOrderError, Venue, VenueOrder, VenueOrderRef

from .conftest import GatewayDatabaseUrls as Database
from .conftest import RunGateway
from .fake_venue import TIMEOUT_SECONDS, FakeVenue
from .test_send_recovery import submit_and_lose, wait_for_status
from .trader import Trader

QUIET_SECONDS = 0.5
"""Many times the longest wait between two repeats in these tests."""


@pytest.fixture(autouse=True)
def _repeat_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)
    monkeypatch.setattr("meridian.gateway._kill_switch.RETRY_SECONDS", 0.02)
    monkeypatch.setattr("meridian.gateway._saved_cancels.FIRST_REPEAT_SECONDS", 0.02)
    monkeypatch.setattr("meridian.gateway._saved_cancels.LONGEST_REPEAT_SECONDS", 0.05)


def wait_until(is_done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while not is_done():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def set_kill_switch(trader: Trader, action: str) -> None:
    response = trader.client.post(trader.kill_switch_url, json={"action": action})
    assert response.status_code == 200, response.text


def lose_cancel(trader: Trader, venue: FakeVenue) -> VenueOrderRef:
    """Cancel an Order that the Venue holds, without the Venue getting the cancel."""
    ref = trader.place()
    venue.next_cancel_error = ConnectionError("venue unreachable")
    trader.cancel(ref)
    return ref


def test_cancel_the_venue_did_not_get_is_repeated_until_the_order_ends(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = lose_cancel(trader, fake_venue)

    wait_until(lambda: len(fake_venue.cancel_requests) >= 3)
    fake_venue.confirm_cancel(ref)
    assert trader.progress(ref) == ("CANCELED", "0")

    time.sleep(QUIET_SECONDS / 5)  # For a repeat that was under way.
    fake_venue.cancel_requests.clear()
    time.sleep(QUIET_SECONDS)
    assert fake_venue.cancel_requests == []


def test_cancel_saved_by_an_earlier_gateway_is_passed_on(
    run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    with run_gateway("alice", "bob") as [alice, bob]:
        lost = [lose_cancel(trader, fake_venue) for trader in (alice, bob)]
        alice.place()
        fake_venue.confirm_cancel(ended := lose_cancel(alice, fake_venue))
    fake_venue.cancel_requests.clear()

    with run_gateway("alice", "bob") as [alice, bob]:
        wait_until(lambda: set(fake_venue.cancel_requests) >= set(lost))
        for ref in lost:
            fake_venue.confirm_cancel(ref)
        assert alice.progress(ended) == ("CANCELED", "0")
        assert bob.progress(lost[1]) == ("CANCELED", "0")

    assert set(fake_venue.cancel_requests) == set(lost)
    assert fake_venue.lookups == []


def test_cancel_by_a_kill_switch_outlasts_its_release(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = trader.place()
    fake_venue.next_cancel_error = ConnectionError("venue unreachable")
    set_kill_switch(trader, "engage")
    set_kill_switch(trader, "release")
    fake_venue.cancel_requests.clear()
    later = trader.place()

    wait_until(lambda: ref in fake_venue.cancel_requests)

    assert set(fake_venue.cancel_requests) == {ref}
    assert trader.progress(later) == ("ACCEPTED", "0")


def test_kill_switch_whose_commit_lost_its_answer_still_cancels_after_its_release(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = trader.place()
    commit = Connection.commit
    is_lost = False

    async def commit_without_answer(connection: Connection) -> None:
        nonlocal is_lost
        await commit(connection)
        if not is_lost and connection.changed_account_id is not None:
            is_lost = True
            await connection.close()
            raise psycopg.OperationalError("the connection was lost")

    # Long enough that the switch is released before anything looks at it again.
    monkeypatch.setattr("meridian.gateway._saved_cancels.FIRST_REPEAT_SECONDS", 0.5)
    monkeypatch.setattr("meridian.gateway._kill_switch.RETRY_SECONDS", 0.5)
    time.sleep(0.1)
    monkeypatch.setattr(Connection, "commit", commit_without_answer)
    with pytest.raises(psycopg.OperationalError):
        trader.client.post(trader.kill_switch_url, json={"action": "engage"})
    set_kill_switch(trader, "release")

    fake_venue.wait_for_cancel()

    assert set(fake_venue.cancel_requests) == {ref}


def test_cancel_under_way_is_not_repeated_beside_itself(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = trader.place()
    under_way = most_at_once = finished = 0

    async def cancel_slowly(_: VenueOrderRef, __: Symbol) -> None:
        nonlocal under_way, most_at_once, finished
        under_way += 1
        most_at_once = max(most_at_once, under_way)
        await asyncio.sleep(0.2)
        under_way -= 1
        finished += 1

    monkeypatch.setattr(fake_venue, "cancel", cancel_slowly)
    trader.cancel(ref)
    set_kill_switch(trader, "engage")
    wait_until(lambda: finished >= 3)

    assert most_at_once == 1


def test_cancel_of_an_order_the_venue_does_not_have_open_is_given_up(
    run_gateway: RunGateway, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[VenueOrderRef] = []

    async def know_nothing(ref: VenueOrderRef, _: Symbol) -> None:
        requests.append(ref)
        raise UnknownOrderError(ref)

    with run_gateway() as [trader]:
        ref = trader.place()
        monkeypatch.setattr(fake_venue, "cancel", know_nothing)
        # Engaged throughout, because that must not start it over either.
        set_kill_switch(trader, "engage")
        wait_until(lambda: len(requests) == UNKNOWN_ANSWERS)
        time.sleep(QUIET_SECONDS)
        assert requests == [ref] * UNKNOWN_ANSWERS
        # The report of what ended it can still arrive.
        assert trader.progress(ref) == ("PENDING_CANCEL", "0")
        fake_venue.fill(ref, "1.5")
        assert trader.progress(ref) == ("FILLED", "1.5")


def test_cancel_of_an_order_without_an_answer_need_not_be_repeated_by_the_user(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    order = submit_and_lose(trader, fake_venue)
    fake_venue.next_lookup_error = ConnectionError("venue unreachable")

    trader.cancel(order.ref)
    wait_for_status(trader, order.ref, "CANCELED")

    assert fake_venue.lookups == [order.ref] * 2
    assert fake_venue.submitted == [order]


def test_lookups_of_an_order_without_an_answer_are_not_given_up(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = submit_and_lose(trader, fake_venue)
    failures = UNKNOWN_ANSWERS + 2

    async def know_nothing(ref: VenueOrderRef, _: Symbol) -> None:
        raise UnknownOrderError(ref)

    async def fail_for_a_while(order: VenueOrder) -> bool:
        fake_venue.lookups.append(order.ref)
        if len(fake_venue.lookups) <= failures:
            raise ConnectionError("there may have been a Venue reset")
        return False

    monkeypatch.setattr(fake_venue, "cancel", know_nothing)
    monkeypatch.setattr(fake_venue, "has_order", fail_for_a_while)
    trader.cancel(order.ref)

    wait_for_status(trader, order.ref, "CANCELED")


def test_hanging_repeats_do_not_hold_up_a_kill_switch(
    trader: Trader, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch, database: Database
) -> None:
    stuck, other = trader.place(), trader.place()
    requested: list[VenueOrderRef] = []

    async def hang_for_the_first(ref: VenueOrderRef, _: Symbol) -> None:
        requested.append(ref)
        if ref == stuck:
            if requested.count(stuck) == 1:
                raise ConnectionError("venue unreachable")
            await asyncio.Event().wait()

    monkeypatch.setattr(fake_venue, "cancel", hang_for_the_first)
    trader.cancel(stuck)
    wait_until(lambda: requested.count(stuck) == 2)
    # Engaged without a gateway to act on it, so only the sweep can cancel the other Order.
    with psycopg.connect(database.owner) as connection:
        connection.execute(
            "INSERT INTO kill_switches (scope, account_id, engaged_by) "
            "SELECT 'account', id, user_id FROM accounts"
        )

    wait_until(lambda: other in requested)


def test_fill_delivered_again_does_not_stop_the_repeats(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = trader.place()
    fill_id = fake_venue.fill(ref, "1")
    fake_venue.next_cancel_error = ConnectionError("venue unreachable")
    trader.cancel(ref)

    fake_venue.fill(ref, "1", fill_id=fill_id)  # With the first, more than the Order's quantity.
    fake_venue.cancel_requests.clear()

    wait_until(lambda: len(fake_venue.cancel_requests) >= 2)
    assert trader.progress(ref) == ("PENDING_CANCEL", "1")


def test_repeats_leave_an_order_to_the_task_that_recovers_it(
    run_gateway: RunGateway, fake_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_gateway() as [trader]:
        order = submit_and_lose(trader, fake_venue)
    lookups = 0

    async def look_up_slowly(_: VenueOrder) -> bool:
        nonlocal lookups
        lookups += 1
        await asyncio.sleep(QUIET_SECONDS)
        return False

    monkeypatch.setattr(fake_venue, "has_order", look_up_slowly)
    with run_gateway() as [trader]:
        wait_until(lambda: lookups == 1)
        trader.cancel(order.ref)
        wait_for_status(trader, order.ref, "CANCELED")

    assert lookups == 1
    assert fake_venue.cancel_requests == [order.ref]  # The User's own.
    assert fake_venue.submitted == [order]


# The schedule, by a clock of its own.


def new_ref() -> VenueOrderRef:
    return VenueOrderRef(uuid4(), str(uuid4()))


def test_repeats_are_spaced_ever_further_up_to_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    monkeypatch.setattr("meridian.gateway._saved_cancels.time.monotonic", lambda: now)
    monkeypatch.setattr("meridian.gateway._saved_cancels.FIRST_REPEAT_SECONDS", 5.0)
    monkeypatch.setattr("meridian.gateway._saved_cancels.LONGEST_REPEAT_SECONDS", 30.0)
    cancels = SavedCancels()
    ref = new_ref()
    attempts: list[float] = []
    assert cancels.begin(Venue.SIMULATOR, ref, Symbol.BTCUSDT)
    cancels.finish(ref)
    for second in range(120):
        now = float(second)
        for order in cancels.due(Venue.SIMULATOR, 10):
            assert cancels.begin(Venue.SIMULATOR, order.ref, order.symbol)
            cancels.finish(order.ref)
            attempts.append(now)

    assert attempts == [5, 15, 35, 65, 95]


def test_cancel_asked_for_while_another_is_under_way_is_not_given_up_with_it() -> None:
    cancels = SavedCancels()
    order = (Venue.SIMULATOR, new_ref(), Symbol.BTCUSDT)
    for _ in range(UNKNOWN_ANSWERS - 1):
        assert cancels.begin(*order)
        assert cancels.finish(order[1], is_unknown=True)
    assert cancels.begin(*order)

    assert not cancels.begin(*order)  # The Order arrived meanwhile, so this one could end it.

    assert cancels.finish(order[1], is_unknown=True)
    assert [each.ref for each in cancels.due(Venue.SIMULATOR, 1)] == [order[1]]


def test_one_round_takes_the_longest_waiting_of_its_own_venue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr("meridian.gateway._saved_cancels.time.monotonic", lambda: now)
    cancels = SavedCancels()
    refs = [new_ref() for _ in range(3)]
    for ref in refs:
        now += 1
        cancels.expect(Venue.SIMULATOR, ref, Symbol.BTCUSDT)
    cancels.expect(Venue.BINANCE_TESTNET, new_ref(), Symbol.BTCUSDT)
    now += 10

    assert [order.ref for order in cancels.due(Venue.SIMULATOR, 2)] == refs[:2]


def test_account_with_many_cancels_does_not_hold_up_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr("meridian.gateway._saved_cancels.time.monotonic", lambda: now)
    cancels = SavedCancels()
    busy = uuid4()
    for number in range(100):
        cancels.expect(Venue.SIMULATOR, VenueOrderRef(busy, str(number)), Symbol.BTCUSDT)
    now += 1
    other = new_ref()
    cancels.expect(Venue.SIMULATOR, other, Symbol.BTCUSDT)
    now += 10

    due = [order.ref for order in cancels.due(Venue.SIMULATOR, 10)]

    assert other in due
    assert due[0] == VenueOrderRef(busy, "0")
    assert len(due) == 10


def test_defaults_are_gentle_on_a_venue() -> None:
    # Read at import, before the fixture changed them.
    assert (FIRST_REPEAT_SECONDS, LONGEST_REPEAT_SECONDS) == (5.0, 30.0)
