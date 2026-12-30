"""Transactions whose commit loses its answer: what follows one must still happen."""

import asyncio
from collections.abc import Callable
from enum import Enum, auto

import psycopg
import pytest
from psycopg.pq import PGconn

from meridian.gateway.database import Connection

from .conftest import GatewayDatabaseUrls, RunGateway
from .fake_venue import FakeVenue
from .saved_events import outbox
from .test_send_recovery import wait_for_status
from .trader import MARKET_SELL, Trader


class Commit(Enum):
    """What becomes of a commit whose answer is lost."""

    DONE = auto()
    DONE_LATER = auto()
    NEVER_ARRIVED = auto()


type LoseAnswer = Callable[[Commit], None]
"""Lose the answer to the next commit that changes an Order."""


@pytest.fixture(autouse=True)
def _retry_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.01)
    monkeypatch.setattr("meridian.gateway._kill_switch.RETRY_SECONDS", 0.05)


@pytest.fixture
def lose_answer(monkeypatch: pytest.MonkeyPatch) -> LoseAnswer:
    commit = Connection.commit
    lost: list[Commit] = []
    late: set[asyncio.Task[None]] = set()

    async def commit_later(abandoned: Connection) -> None:
        await asyncio.sleep(0.3)
        await commit(abandoned)
        await abandoned.close()

    async def commit_without_answer(connection: Connection) -> None:
        if not lost or connection.changed_account_id is None:
            await commit(connection)
            return
        match lost.pop():
            case Commit.DONE:
                await commit(connection)
            case Commit.DONE_LATER:
                # The server still has the transaction open when the client gives up on it.
                abandoned = Connection(connection.pgconn)
                connection.pgconn = PGconn.connect(b"host=/nowhere")
                late.add(asyncio.create_task(commit_later(abandoned)))
            case Commit.NEVER_ARRIVED:
                pass
        await connection.close()
        raise psycopg.OperationalError("the connection was lost")

    monkeypatch.setattr(Connection, "commit", commit_without_answer)
    return lost.append


def submit_without_answer(trader: Trader, key: str) -> None:
    with pytest.raises(psycopg.OperationalError):
        trader.submit(key=key)


@pytest.mark.parametrize("commit", [Commit.DONE, Commit.DONE_LATER])
def test_saved_order_is_sent_once(
    commit: Commit, trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    lose_answer(commit)
    submit_without_answer(trader, "k")

    retry = trader.submit(key="k")
    ref = trader.ref(retry.json()["id"])
    wait_for_status(trader, ref, "ACCEPTED")

    assert retry.status_code == 201
    assert len(trader.list()) == 1
    assert fake_venue.lookups == [ref]
    assert [order.ref for order in fake_venue.submitted] == [ref]


def test_saved_order_is_sent_without_a_retry(
    trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    lose_answer(Commit.DONE)
    submit_without_answer(trader, "k")

    [order] = trader.list()
    wait_for_status(trader, trader.ref(order["id"]), "ACCEPTED")

    assert len(fake_venue.submitted) == 1


def test_retry_during_the_send_does_not_send_again(
    trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    fake_venue.hold_acknowledgements()
    lose_answer(Commit.DONE)
    submit_without_answer(trader, "k")
    assert fake_venue.submit_arrived.wait(10)

    ref = trader.ref(trader.submit(key="k").json()["id"])
    fake_venue.release_acknowledgements()
    wait_for_status(trader, ref, "ACCEPTED")

    assert [order.ref for order in fake_venue.submitted] == [ref]


def test_order_that_was_not_saved_is_never_sent(
    trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    lose_answer(Commit.NEVER_ARRIVED)
    submit_without_answer(trader, "k")

    ref = trader.ref(trader.submit(key="k").json()["id"])
    wait_for_status(trader, ref, "ACCEPTED")

    assert len(trader.list()) == 1
    assert [order.ref for order in fake_venue.submitted] == [ref]


def test_saved_market_order_is_not_sent_once_it_is_too_old(
    trader: Trader,
    fake_venue: FakeVenue,
    lose_answer: LoseAnswer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.MARKET_ORDER_MAX_AGE_SECONDS", 0)
    lose_answer(Commit.DONE)
    with pytest.raises(psycopg.OperationalError):
        trader.submit(MARKET_SELL, key="k")

    ref = trader.ref(trader.list()[0]["id"])
    wait_for_status(trader, ref, "CANCELED")

    assert trader.order(ref)["reason"] == "market Order too old to send"
    assert fake_venue.submitted == []


def test_only_the_recovery_looks_up_an_order_that_is_canceled_meanwhile(
    trader: Trader,
    fake_venue: FakeVenue,
    lose_answer: LoseAnswer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._order_router.RETRY_SECONDS", 0.5)
    fake_venue.next_submit_error = ConnectionError("venue unreachable")
    fake_venue.hold_acknowledgements()
    lose_answer(Commit.DONE)
    submit_without_answer(trader, "k")
    assert fake_venue.submit_arrived.wait(10)
    ref = trader.ref(trader.list()[0]["id"])

    fake_venue.release_acknowledgements()
    trader.cancel(ref)
    assert fake_venue.lookups == [ref]
    wait_for_status(trader, ref, "CANCELED")

    assert fake_venue.lookups == [ref] * 2
    assert len(fake_venue.submitted) == 1
    assert fake_venue.placed == []


@pytest.mark.parametrize("commit", [Commit.DONE, Commit.DONE_LATER])
def test_saved_cancel_is_passed_on(
    commit: Commit, trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    ref = trader.place()
    lose_answer(commit)
    with pytest.raises(psycopg.OperationalError):
        trader.cancel(ref)

    wait_for_status(trader, ref, "PENDING_CANCEL")
    fake_venue.wait_for_cancel()

    assert fake_venue.cancel_requests == [ref]


def test_saved_cancel_ends_an_order_the_venue_never_got(
    trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    fake_venue.next_submit_error = ConnectionError("venue unreachable")
    ref = trader.place()
    lose_answer(Commit.DONE)
    with pytest.raises(psycopg.OperationalError):
        trader.cancel(ref)

    wait_for_status(trader, ref, "CANCELED")

    assert fake_venue.placed == []


def test_cancel_that_was_not_saved_is_not_passed_on(
    run_gateway: RunGateway, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    with run_gateway() as [trader]:
        ref = trader.place()
        lose_answer(Commit.NEVER_ARRIVED)
        with pytest.raises(psycopg.OperationalError):
            trader.cancel(ref)
        # Saved after it, so by then the lost one has been looked into.
        later = trader.place()
        trader.cancel(later)
        assert trader.progress(ref) == ("ACCEPTED", "0")

    assert fake_venue.cancel_requests == [later]


def test_saved_kill_switch_cancels_the_open_orders(
    trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    ref = trader.place()
    lose_answer(Commit.DONE)
    with pytest.raises(psycopg.OperationalError):
        trader.client.post(trader.kill_switch_url, json={"action": "engage"})

    fake_venue.wait_for_cancel()

    assert set(fake_venue.cancel_requests) == {ref}


def test_cancel_requested_during_a_send_is_passed_on_when_its_acknowledgement_is_saved(
    trader: Trader, fake_venue: FakeVenue, lose_answer: LoseAnswer
) -> None:
    fake_venue.hold_acknowledgements()
    lose_answer(Commit.DONE)
    submit_without_answer(trader, "k")
    assert fake_venue.submit_arrived.wait(10)
    ref = trader.ref(trader.list()[0]["id"])
    trader.cancel(ref)
    fake_venue.cancel_requests.clear()
    fake_venue.cancel_arrived.clear()

    lose_answer(Commit.DONE)
    fake_venue.release_acknowledgements()
    fake_venue.wait_for_cancel()

    assert set(fake_venue.cancel_requests) == {ref}
    assert len(fake_venue.submitted) == 1


@pytest.mark.parametrize("commit", [Commit.DONE, Commit.NEVER_ARRIVED])
def test_what_the_venue_reports_is_recorded_once(
    commit: Commit,
    trader: Trader,
    fake_venue: FakeVenue,
    lose_answer: LoseAnswer,
    database: GatewayDatabaseUrls,
) -> None:
    ref = trader.place()

    lose_answer(commit)
    fake_venue.fill(ref, "0.5")
    assert trader.progress(ref) == ("PARTIALLY_FILLED", "0.5")
    lose_answer(commit)
    fake_venue.confirm_cancel(ref)
    assert trader.progress(ref) == ("CANCELED", "0.5")

    statuses = [event["status"] for event in outbox(database, "orders")]
    assert statuses == ["PENDING_SEND", "ACCEPTED", "PARTIALLY_FILLED", "CANCELED"]
