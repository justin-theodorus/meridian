"""More submits than the gateway can take: some are refused at once, and all else goes on."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial

import psycopg
import pytest
from httpx2 import Response
from processes import until
from prometheus_client import REGISTRY
from psycopg_pool import PoolTimeout
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from meridian.gateway._kill_switch_state import _ACCOUNT_SWITCH_LOCK
from meridian.gateway._submit_gate import (
    MAX_BEHIND_SECONDS,
    MAX_WAIT_SECONDS,
    SUBMITS_AT_ONCE,
    WAITING_SUBMITS,
    SubmitGate,
)

from .conftest import GatewayDatabaseUrls
from .fake_venue import FakeVenue
from .trader import MARKET_SELL, Trader

SUBMITS = 60
"""Far more than the gateway keeps."""
AT_ONCE_SECONDS = 3
"""What a refusal may take here, with room for a busy machine."""

type Crowd = dict[str, Future[Response]]
"""Submits under way, by Idempotency key."""


@contextmanager
def crowded(database: GatewayDatabaseUrls, trader: Trader) -> Iterator[Crowd]:
    """Have many submits of one Account under way, none of which can end before the context does."""
    with (
        ThreadPoolExecutor(SUBMITS) as threads,
        psycopg.connect(database.owner, autocommit=True) as holder,
    ):
        holder.execute(
            "SELECT pg_advisory_lock(%s, hashtext(%s))", (_ACCOUNT_SWITCH_LOCK, trader.account_id)
        )
        try:
            yield {
                key: threads.submit(partial(trader.submit, key=key))
                for key in (f"crowd-{number}" for number in range(SUBMITS))
            }
        finally:
            holder.execute("SELECT pg_advisory_unlock_all()")


def refused(crowd: Crowd) -> dict[str, Response]:
    return {
        key: submit.result()
        for key, submit in crowd.items()
        if submit.done() and submit.result().status_code == 503
    }


def refusals() -> tuple[float, float]:
    """As counted on their own, and among the requests that the SLO is about."""
    route = {"method": "POST", "route": "/v1/accounts/{account_id}/orders", "status": "503"}
    return (
        REGISTRY.get_sample_value("meridian_submits_refused_total") or 0,
        REGISTRY.get_sample_value("http_server_request_duration_seconds_count", route) or 0,
    )


def test_submits_beyond_the_bound_are_refused_and_can_be_repeated(
    database: GatewayDatabaseUrls, trader: Trader, fake_venue: FakeVenue
) -> None:
    counted = refusals()
    started = time.monotonic()
    with crowded(database, trader) as crowd:
        until(lambda: len(refused(crowd)) >= SUBMITS / 2, "half of the submits are refused")
        assert time.monotonic() - started < AT_ONCE_SECONDS

    answers = {key: submit.result() for key, submit in crowd.items()}
    turned_away = refused(crowd)
    taken = {key: answer for key, answer in answers.items() if key not in turned_away}
    assert {answer.status_code for answer in taken.values()} == {201}
    assert refusals() == tuple(before + len(turned_away) for before in counted)
    for answer in turned_away.values():
        assert int(answer.headers["Retry-After"]) >= 1
        assert "try again" in answer.json()["detail"]
    saved = {order["id"] for order in trader.list()}
    assert saved == {answer.json()["id"] for answer in taken.values()}
    assert {order.ref.venue_client_order_id for order in fake_venue.submitted} == saved

    again = trader.submit(MARKET_SELL, key=next(iter(turned_away)))
    assert again.status_code == 201


def test_everything_but_new_submits_goes_on(
    database: GatewayDatabaseUrls,
    trader: Trader,
    new_trader: Callable[[str], Trader],
    fake_venue: FakeVenue,
) -> None:
    other = new_trader("other")
    filled, canceled, halted = other.place(), other.place(), other.place()

    with crowded(database, trader) as crowd:
        until(lambda: bool(refused(crowd)), "a submit is refused")
        started = time.monotonic()

        fake_venue.fill(filled, "0.5")
        assert other.progress(filled) == ("PARTIALLY_FILLED", "0.5")
        assert other.cancel(canceled).status_code == 202
        engaged = other.client.post(other.kill_switch_url, json={"action": "engage"})
        assert engaged.json()["is_engaged"]
        assert {canceled, halted} <= set(fake_venue.cancel_requests)
        assert other.client.get("/healthz").status_code == 200

        assert time.monotonic() - started < AT_ONCE_SECONDS
        assert other.submit().status_code == 503


def test_submits_wait_while_fills_do_and_everything_else_goes_on(
    trader: Trader, fake_venue: FakeVenue
) -> None:
    resting = trader.place()
    fake_venue.updates_wait_since = time.monotonic() - 60
    behind = {"venue": "simulator"}
    assert (REGISTRY.get_sample_value("meridian_venue_updates_behind_seconds", behind) or 0) >= 60

    refusal = trader.submit(key="again")
    assert (refusal.status_code, refusal.headers["Retry-After"]) == (503, "1")
    fake_venue.fill(resting, "0.5")
    assert trader.cancel(resting).status_code == 202

    fake_venue.updates_wait_since = None
    assert trader.submit(key="again").status_code == 201
    assert REGISTRY.get_sample_value("meridian_venue_updates_behind_seconds", behind) == 0


SUBMIT: Scope = {"type": "http", "method": "POST", "path": "/v1/submits"}


class Client:
    """One request to a gate, whose body arrives when the test says so."""

    def __init__(self, gate: ASGIApp, scope: Scope = SUBMIT, *, sends_body: bool = True) -> None:
        self.status: int | None = None
        self._messages: asyncio.Queue[Message] = asyncio.Queue()
        if sends_body:
            self.send_body()
        self.request = asyncio.ensure_future(gate(dict(scope), self._messages.get, self._answer))

    def send_body(self) -> None:
        self._messages.put_nowait({"type": "http.request", "body": b"{}", "more_body": False})

    def leave(self) -> None:
        self._messages.put_nowait({"type": "http.disconnect"})

    async def _answer(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]


async def answer(send: Send, status: int = 201) -> None:
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def gated(
    app: Callable[[Scope, Receive, Send], Awaitable[None]],
    seconds_behind: Callable[[], float] = lambda: 0,
) -> SubmitGate:
    return SubmitGate(app, "/v1/submits", seconds_behind)


def test_only_as_many_submits_as_fit_are_worked_on_and_the_next_ones_wait() -> None:
    async def run() -> None:
        may_answer = asyncio.Event()
        under_way: list[Scope] = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            assert (await receive())["body"] == b"{}"
            under_way.append(scope)
            await may_answer.wait()
            await answer(send)

        gate = gated(app)
        kept = [Client(gate) for _ in range(SUBMITS_AT_ONCE + WAITING_SUBMITS)]
        await settle()
        assert len(under_way) == SUBMITS_AT_ONCE
        turned_away = Client(gate)
        await turned_away.request
        assert turned_away.status == 503
        cancel = Client(gate, {**SUBMIT, "method": "DELETE"})
        await settle()
        assert len(under_way) == SUBMITS_AT_ONCE + 1

        may_answer.set()
        await asyncio.gather(*(client.request for client in [*kept, cancel]))
        assert {client.status for client in kept} == {201}

    asyncio.run(run())


def test_a_submit_that_waits_too_long_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_WAIT_SECONDS <= 1
    monkeypatch.setattr("meridian.gateway._submit_gate.MAX_WAIT_SECONDS", 0.05)

    async def run() -> None:
        async def hang(scope: Scope, receive: Receive, send: Send) -> None:
            await asyncio.Event().wait()

        gate = gated(hang)
        stuck = [Client(gate) for _ in range(SUBMITS_AT_ONCE)]
        await settle()
        waiting = Client(gate)
        await waiting.request
        assert waiting.status == 503
        assert not any(client.request.done() for client in stuck)
        for client in stuck:
            client.request.cancel()

    asyncio.run(run())


def test_a_submit_goes_on_once_the_updates_are_current() -> None:
    async def run() -> None:
        behind = MAX_BEHIND_SECONDS * 2

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await answer(send)

        gate = gated(app, lambda: behind)
        # Those that have a turn wait too.
        gone, *kept = [Client(gate) for _ in range(WAITING_SUBMITS)]
        await settle()
        assert {client.status for client in [gone, *kept]} == {None}
        turned_away = Client(gate)
        await turned_away.request
        assert turned_away.status == 503
        # Its turn has to go to another.
        gone.request.cancel()

        behind = MAX_BEHIND_SECONDS
        await asyncio.gather(*(client.request for client in kept))
        assert {client.status for client in kept} == {201}

    asyncio.run(run())


def test_submits_refused_because_updates_wait_give_their_turns_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway._submit_gate.MAX_WAIT_SECONDS", 0.05)

    async def run() -> None:
        behind = MAX_BEHIND_SECONDS * 2

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await answer(send)

        gate = gated(app, lambda: behind)
        refused = [Client(gate) for _ in range(SUBMITS_AT_ONCE * 2)]
        await asyncio.gather(*(client.request for client in refused))
        assert {client.status for client in refused} == {503}

        behind = 0
        clients = [Client(gate) for _ in range(SUBMITS_AT_ONCE * 2)]
        await asyncio.gather(*(client.request for client in clients))
        assert {client.status for client in clients} == {201}

    asyncio.run(run())


def test_sending_to_the_venue_and_slow_clients_hold_up_no_submit() -> None:
    async def run() -> None:
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await answer(send)
            await asyncio.Event().wait()

        gate = gated(app)
        slow = [Client(gate, sends_body=False) for _ in range(SUBMITS_AT_ONCE + WAITING_SUBMITS)]
        await settle()
        clients = [Client(gate) for _ in range(SUBMITS_AT_ONCE * 3)]
        await settle()
        assert {client.status for client in clients} == {201}
        slow[0].leave()
        await slow[0].request
        slow[1].send_body()
        await settle()
        assert (slow[0].status, slow[1].status) == (None, 201)
        for client in [*slow, *clients]:
            client.request.cancel()

    asyncio.run(run())


def test_a_client_that_does_not_read_its_answer_holds_up_no_submit() -> None:
    async def run() -> None:
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await answer(send)

        async def receive_body() -> Message:
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send_to_full_connection(message: Message) -> None:
            await asyncio.Event().wait()

        gate = gated(app)
        unread = [
            asyncio.ensure_future(gate(dict(SUBMIT), receive_body, send_to_full_connection))
            for _ in range(SUBMITS_AT_ONCE)
        ]
        await settle()
        client = Client(gate)
        await settle()
        assert client.status == 201
        for request in unread:
            request.cancel()

    asyncio.run(run())


def test_a_submit_that_got_no_connection_is_refused_and_other_errors_are_not_hidden() -> None:
    async def run() -> None:
        failure: Exception = PoolTimeout()
        is_answered = False

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            if is_answered:
                await answer(send)
            raise failure

        gate = gated(app)
        # More than there are turns, so that each has to be given back.
        for _ in range(SUBMITS_AT_ONCE + 1):
            client = Client(gate)
            await client.request
            assert client.status == 503

        failure = psycopg.OperationalError("the connection was lost, perhaps during the commit")
        for _ in range(SUBMITS_AT_ONCE + 1):
            client = Client(gate)
            with pytest.raises(psycopg.OperationalError):
                await client.request
            assert client.status is None

        failure, is_answered = PoolTimeout(), True
        client = Client(gate)
        with pytest.raises(PoolTimeout):
            await client.request
        assert client.status == 201

    asyncio.run(run())
