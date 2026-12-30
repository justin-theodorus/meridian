import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from meridian.gateway.venue import VenueOrderRef

from .conftest import PASSWORD, GatewayDatabaseUrls, RunGateway
from .fake_venue import TIMEOUT_SECONDS, FakeVenue
from .killed_gateway import KillPoint, submit_and_kill
from .saved_events import outbox
from .trader import MARKET_SELL, Trader

GLOBAL = "/v1/kill-switch"
RELEASED = {"is_engaged": False, "engaged_at": None}


def switch(client: TestClient, url: str, action: str) -> dict[str, Any]:
    response = client.post(url, json={"action": action})
    assert response.status_code == 200, response.text
    state: dict[str, Any] = response.json()
    assert client.get(url).json() == state
    return state


def wait_until(is_done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while not is_done():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.fixture
def operator(new_client: Callable[[], TestClient], create_user: Callable[..., None]) -> TestClient:
    create_user("operator", role="operator")
    client = new_client()
    client.post("/v1/sessions", json={"username": "operator", "password": PASSWORD})
    return client


@pytest.fixture(params=["account", "global"])
def scope(request: pytest.FixtureRequest) -> str:
    name: str = request.param
    return name


@pytest.fixture
def set_switch(scope: str, trader: Trader, operator: TestClient) -> Callable[[str], dict[str, Any]]:
    """Engage or release the trader's own switch, or the global one."""
    if scope == "global":
        return lambda action: switch(operator, GLOBAL, action)
    return lambda action: switch(trader.client, trader.kill_switch_url, action)


def test_engaged_switch_refuses_submits_and_saves_nothing_until_it_is_released(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader, fake_venue: FakeVenue
) -> None:
    engaged = set_switch("engage")

    assert engaged["is_engaged"] is True
    assert datetime.fromisoformat(engaged["engaged_at"]).tzinfo is not None
    refused = trader.submit(key="k")
    assert refused.status_code == 423
    assert "Kill switch" in refused.json()["detail"]
    assert trader.list() == []
    assert fake_venue.submitted == []

    assert set_switch("release") == RELEASED
    assert trader.submit(key="k").status_code == 201


def test_engaging_cancels_every_open_order_and_leaves_ended_ones_and_the_position_alone(
    set_switch: Callable[[str], dict[str, Any]],
    trader: Trader,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
) -> None:
    accepted, partly_filled, canceling, filled = (trader.place() for _ in range(4))
    fake_venue.fill(partly_filled, "0.5")
    fake_venue.fill(filled, "1.5")
    trader.cancel(canceling)
    fake_venue.cancel_requests.clear()

    set_switch("engage")

    # The cancel that was under way is asked for again, because the first request may have failed.
    assert set(fake_venue.cancel_requests) == {accepted, partly_filled, canceling}
    assert trader.progress(accepted) == ("PENDING_CANCEL", "0")
    assert trader.progress(partly_filled) == ("PENDING_CANCEL", "0.5")
    assert trader.progress(filled) == ("FILLED", "1.5")
    announced = [
        event["status"]
        for event in outbox(database, "orders")
        if event["order_id"] == accepted.venue_client_order_id
    ]
    assert announced[-1] == "PENDING_CANCEL"
    for ref in (accepted, partly_filled, canceling):
        fake_venue.confirm_cancel(ref)
    assert trader.progress(partly_filled) == ("CANCELED", "0.5")
    assert len(fake_venue.submitted) == 4


def test_order_on_its_way_to_the_venue_is_canceled_once_it_arrives(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.hold_acknowledgements()
    with ThreadPoolExecutor() as threads:
        submitted = threads.submit(trader.submit)
        assert fake_venue.submit_arrived.wait(TIMEOUT_SECONDS)
        [pending] = trader.list()
        assert pending["status"] == "PENDING_SEND"

        set_switch("engage")
        ref = trader.ref(pending["id"])
        assert trader.progress(ref) == ("PENDING_CANCEL", "0")
        fake_venue.cancel_requests.clear()
        fake_venue.release_acknowledgements()
        assert submitted.result().status_code == 201

    assert fake_venue.cancel_requests == [ref]


def test_cancels_still_work_while_engaged(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader, fake_venue: FakeVenue
) -> None:
    ref = trader.place()
    set_switch("engage")
    fake_venue.cancel_requests.clear()

    assert trader.cancel(ref).status_code == 202

    assert ref in fake_venue.cancel_requests
    fake_venue.confirm_cancel(ref)
    assert trader.progress(ref) == ("CANCELED", "0")


def test_retry_of_a_submit_from_before_still_gets_its_original_answer(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader
) -> None:
    original = trader.submit(key="k")
    set_switch("engage")

    retry = trader.submit(key="k")

    assert (retry.status_code, retry.content) == (201, original.content)
    assert trader.submit(MARKET_SELL, key="k").status_code == 409


def waiting_for_a_lock(database: GatewayDatabaseUrls) -> int:
    with psycopg.connect(database.owner) as connection:
        row = connection.execute(
            """
            SELECT count(*) FROM pg_stat_activity
            WHERE datname = current_database() AND wait_event_type = 'Lock'
            """
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_engaging_waits_for_a_submit_under_way_and_cancels_its_order(
    set_switch: Callable[[str], dict[str, Any]],
    trader: Trader,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
) -> None:
    first = trader.place()
    with ThreadPoolExecutor() as threads, closing(psycopg.connect(database.owner)) as blocker:
        blocker.execute("SELECT * FROM exposures FOR UPDATE")
        submitted = threads.submit(trader.submit)
        wait_until(lambda: waiting_for_a_lock(database) == 1)
        engaged = threads.submit(set_switch, "engage")
        wait_until(lambda: waiting_for_a_lock(database) == 2)
        assert not engaged.done()
        blocker.rollback()
        order = submitted.result()
        engaged.result()

    assert order.status_code == 201
    second = trader.ref(order.json()["id"])
    assert {order["status"] for order in trader.list()} == {"PENDING_CANCEL"}
    assert set(fake_venue.cancel_requests) == {first, second}


def test_submit_that_races_an_engage_under_way_is_refused(
    trader: Trader, database: GatewayDatabaseUrls
) -> None:
    trader.place()
    with ThreadPoolExecutor() as threads, closing(psycopg.connect(database.owner)) as blocker:
        blocker.execute("SELECT * FROM orders FOR UPDATE")
        engaged = threads.submit(switch, trader.client, trader.kill_switch_url, "engage")
        wait_until(lambda: waiting_for_a_lock(database) == 1)
        submitted = threads.submit(trader.submit)
        wait_until(lambda: waiting_for_a_lock(database) == 2)
        assert not submitted.done()
        blocker.rollback()
        engaged.result()

    assert submitted.result().status_code == 423
    assert len(trader.list()) == 1


def test_no_submit_from_a_burst_survives_an_engage_in_the_middle_of_it(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader, fake_venue: FakeVenue
) -> None:
    with ThreadPoolExecutor(8) as threads:
        before: list[Future[Any]] = [threads.submit(trader.submit) for _ in range(10)]
        engaged = threads.submit(set_switch, "engage")
        after = [threads.submit(trader.submit) for _ in range(20)]
        engaged.result()
        late = trader.submit()
        answers = [each.result().status_code for each in before + after]

    assert late.status_code == 423
    assert set(answers) <= {201, 423}
    orders = trader.list()
    assert len(orders) == answers.count(201)
    assert {order["status"] for order in orders} <= {"PENDING_CANCEL"}
    refs = {order.ref for order in fake_venue.placed}
    assert refs == {trader.ref(order["id"]) for order in orders}
    assert refs <= set(fake_venue.cancel_requests)


def test_account_switch_leaves_other_accounts_trading(
    trader: Trader, new_trader: Callable[[str], Trader], fake_venue: FakeVenue
) -> None:
    other = new_trader("alice")
    others_order = other.place()

    switch(trader.client, trader.kill_switch_url, "engage")

    assert other.progress(others_order) == ("ACCEPTED", "0")
    assert other.submit().status_code == 201
    assert fake_venue.cancel_requests == []
    assert other.client.get(other.kill_switch_url).json() == RELEASED


def test_global_switch_stops_every_account_and_does_not_release_an_accounts_own(
    trader: Trader,
    new_trader: Callable[[str], Trader],
    operator: TestClient,
    fake_venue: FakeVenue,
) -> None:
    other = new_trader("alice")
    refs = {trader.place(), other.place()}

    switch(operator, GLOBAL, "engage")
    assert set(fake_venue.cancel_requests) == refs
    assert trader.client.get(GLOBAL).json()["is_engaged"] is True
    # The owner's own switch is another one, so releasing it lifts nothing.
    switch(trader.client, trader.kill_switch_url, "release")
    assert [each.submit().status_code for each in (trader, other)] == [423, 423]

    switch(trader.client, trader.kill_switch_url, "engage")
    switch(operator, GLOBAL, "release")
    assert [each.submit().status_code for each in (trader, other)] == [423, 201]


def test_only_an_operator_can_set_the_global_switch(
    trader: Trader, operator: TestClient, new_client: Callable[[], TestClient]
) -> None:
    refused = trader.client.post(GLOBAL, json={"action": "engage"})
    assert (refused.status_code, refused.json()["detail"]) == (403, "Only an Operator can do this")
    assert trader.submit().status_code == 201

    engaged = switch(operator, GLOBAL, "engage")
    assert trader.client.post(GLOBAL, json={"action": "release"}).status_code == 403
    assert trader.client.get(GLOBAL).json() == engaged
    for anonymous in (
        new_client().post(GLOBAL, json={"action": "release"}),
        new_client().get(GLOBAL),
    ):
        assert anonymous.status_code == 401


def test_operators_do_not_release_the_switch_of_an_account_they_do_not_own(
    trader: Trader, operator: TestClient
) -> None:
    switch(trader.client, trader.kill_switch_url, "engage")

    assert operator.post(trader.kill_switch_url, json={"action": "release"}).status_code == 404
    assert trader.submit().status_code == 423


def test_bot_reads_the_switches_but_cannot_set_them(
    trader: Trader, operator: TestClient, new_client: Callable[[], TestClient]
) -> None:
    keys_url = f"/v1/accounts/{trader.account_id}/api-keys"
    bot = new_client()
    bot.headers["Authorization"] = f"Bearer {trader.client.post(keys_url).json()['secret']}"
    switch(trader.client, trader.kill_switch_url, "engage")

    for url in (trader.kill_switch_url, GLOBAL):
        assert bot.get(url).status_code == 200
        assert bot.post(url, json={"action": "release"}).status_code == 403
    assert Trader(bot, trader.account_id).submit().status_code == 423


@pytest.mark.parametrize("body", [{}, {"action": "toggle"}, {"action": "engage", "extra": 1}])
def test_unclear_request_is_refused(body: dict[str, Any], trader: Trader) -> None:
    assert trader.client.post(trader.kill_switch_url, json=body).status_code == 422
    assert trader.client.get(trader.kill_switch_url).json() == RELEASED


def test_who_engaged_and_released_is_recorded_each_time(
    scope: str,
    set_switch: Callable[[str], dict[str, Any]],
    trader: Trader,
    database: GatewayDatabaseUrls,
) -> None:
    first = set_switch("engage")
    assert set_switch("engage") == first  # Repeating it changes nothing.
    set_switch("release")
    set_switch("release")
    set_switch("engage")

    with psycopg.connect(database.owner) as connection:
        rows = connection.execute(
            """
            SELECT k.scope, k.account_id::text, e.username, r.username,
                   k.released_at > k.engaged_at
            FROM kill_switches k JOIN users e ON e.id = k.engaged_by
                LEFT JOIN users r ON r.id = k.released_by
            ORDER BY k.engaged_at
            """
        ).fetchall()
    who = "operator" if scope == "global" else "justin"
    account_id = None if scope == "global" else trader.account_id
    assert rows == [(scope, account_id, who, who, True), (scope, account_id, who, None, None)]


@pytest.fixture
def scoped(trader: Trader, database: GatewayDatabaseUrls) -> Iterator[psycopg.Connection]:
    """The gateway's own role, acting for the trader, who is no Operator."""
    with closing(psycopg.connect(database.app)) as connection:
        connection.execute(
            "SELECT set_config('meridian.account_id', %s, false)", (trader.account_id,)
        )
        connection.execute(
            "SELECT set_config('meridian.user_id', user_id::text, false) FROM accounts"
        )
        connection.commit()
        yield connection


def test_database_itself_keeps_the_global_switch_for_operators(
    scoped: psycopg.Connection, operator: TestClient, trader: Trader
) -> None:
    user_id = scoped.execute("SELECT current_user_id()").fetchone()
    assert user_id not in (None, (None,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        scoped.execute(
            "INSERT INTO kill_switches (scope, engaged_by) VALUES ('global', current_user_id())"
        )
    scoped.rollback()
    switch(operator, GLOBAL, "engage")

    released = scoped.execute(
        "UPDATE kill_switches SET released_at = now(), released_by = current_user_id()"
    )

    assert released.rowcount == 0


def test_released_switch_is_history_that_the_gateway_cannot_rewrite(
    scoped: psycopg.Connection, trader: Trader
) -> None:
    switch(trader.client, trader.kill_switch_url, "engage")
    switch(trader.client, trader.kill_switch_url, "release")

    assert scoped.execute("UPDATE kill_switches SET released_at = now()").rowcount == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        scoped.execute("DELETE FROM kill_switches")


def test_cancel_the_venue_did_not_get_is_asked_for_again(
    monkeypatch: pytest.MonkeyPatch, run_gateway: RunGateway, fake_venue: FakeVenue
) -> None:
    monkeypatch.setattr("meridian.gateway._kill_switch.RETRY_SECONDS", 0.05)
    monkeypatch.setattr("meridian.gateway._saved_cancels.FIRST_REPEAT_SECONDS", 0.05)
    with run_gateway() as [trader]:
        ref = trader.place()
        fake_venue.next_cancel_error = ConnectionError("venue unreachable")
        switch(trader.client, trader.kill_switch_url, "engage")

        wait_until(lambda: len(fake_venue.cancel_requests) >= 3)
        fake_venue.confirm_cancel(ref)

        assert trader.progress(ref) == ("CANCELED", "0")


def test_order_that_never_reached_the_venue_ends_without_a_restart(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.next_submit_error = ConnectionError("venue unreachable")
    lost = trader.place()
    assert trader.progress(lost) == ("PENDING_SEND", "0")

    set_switch("engage")

    assert trader.progress(lost) == ("CANCELED", "0")
    assert fake_venue.placed == []
    assert len(fake_venue.submitted) == 1


def test_order_that_reached_the_venue_without_an_answer_is_canceled_there(
    set_switch: Callable[[str], dict[str, Any]], trader: Trader, fake_venue: FakeVenue
) -> None:
    fake_venue.next_submit_error = ConnectionError("connection lost")
    lost = trader.place()
    fake_venue.place(fake_venue.submitted[0])

    set_switch("engage")

    assert trader.progress(lost) == ("PENDING_CANCEL", "0")
    assert fake_venue.cancel_requests == [lost]
    assert len(fake_venue.submitted) == 1


def test_gateway_killed_after_engaging_cancels_the_rest_at_its_restart(
    run_gateway: RunGateway,
    fake_venue: FakeVenue,
    database: GatewayDatabaseUrls,
    create_user: Callable[..., None],
) -> None:
    with run_gateway() as [trader]:
        placed = trader.place()
    # Saved but never sent, and then the switch is engaged without a gateway to act on it.
    submit_and_kill(database.app, trader, KillPoint.BEFORE_SEND, key="k")
    create_user("operator", role="operator")
    with psycopg.connect(database.owner) as connection:
        connection.execute(
            "INSERT INTO kill_switches (scope, engaged_by) "
            "SELECT 'global', id FROM users WHERE username = 'operator'"
        )

    with run_gateway() as [trader]:
        unsent: VenueOrderRef = trader.ref(trader.submit(key="k").json()["id"])
        wait_until(lambda: trader.progress(unsent)[0] == "CANCELED")
        wait_until(lambda: placed in fake_venue.cancel_requests)
        assert trader.progress(placed) == ("PENDING_CANCEL", "0")
        assert trader.submit(key=str(uuid4())).status_code == 423

    assert [order.ref for order in fake_venue.submitted] == [placed]
