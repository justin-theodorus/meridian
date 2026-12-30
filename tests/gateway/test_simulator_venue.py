"""The gateway's Simulator adapter: how long it waits, and what it makes of an unknown order."""

import asyncio
import json
import time
from uuid import UUID, uuid4

import httpx
import pytest

from meridian.gateway.simulator_venue import SimulatorVenue, TapePosition
from meridian.gateway.venue import Symbol, UnknownOrderError, VenueOrderRef

EMPTY_BATCH = b'{"updates": [], "cursor": 7}'


async def next_poll(url: str) -> None:
    async with SimulatorVenue(url) as venue:
        await anext(venue.updates())


def test_poll_gives_up_soon_on_an_address_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never_connect(*_: object, **__: object) -> None:
        await asyncio.Event().wait()

    # What httpx connects with. A dead pod's address cannot be had on every machine.
    monkeypatch.setattr("anyio.connect_tcp", never_connect)
    started_at = time.monotonic()

    with pytest.raises(httpx.ConnectTimeout):
        asyncio.run(asyncio.wait_for(next_poll("http://127.0.0.1:1"), 10))

    assert time.monotonic() - started_at < 5


def test_poll_waits_longer_for_an_answer_than_for_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway.simulator_venue._CONNECT_SECONDS", 0.2)
    polls = 0

    async def answer_late(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal polls
        while await reader.readline() not in (b"\r\n", b""):
            pass
        polls += 1
        await asyncio.sleep(0.5)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(EMPTY_BATCH))
        writer.write(EMPTY_BATCH)
        writer.close()

    async def poll_twice() -> None:
        server = await asyncio.start_server(answer_late, "127.0.0.1", 0)
        host, port = server.sockets[0].getsockname()
        async with server:
            poll = asyncio.create_task(next_poll(f"http://{host}:{port}"))
            while polls < 2 and not poll.done():
                await asyncio.sleep(0.01)
            assert not poll.done(), poll.exception()
            poll.cancel()

    asyncio.run(asyncio.wait_for(poll_twice(), 10))


@pytest.mark.parametrize(
    ("status", "detail", "error"),
    [
        (404, "Order not found", UnknownOrderError),
        (404, "Not Found", httpx.HTTPStatusError),  # Of a server without this route.
        (503, "Order not found", httpx.HTTPStatusError),
    ],
)
def test_cancel_tells_an_unknown_order_from_a_failure(
    status: int, detail: str, error: type[Exception]
) -> None:
    async def cancel() -> None:
        async with SimulatorVenue("http://simulator.test") as venue:
            venue._http._transport = httpx.MockTransport(
                lambda _: httpx.Response(status, json={"detail": detail})
            )
            venue._http._mounts = {}
            await venue.cancel(VenueOrderRef(uuid4(), "any"), Symbol.BTCUSDT)

    with pytest.raises(error):
        asyncio.run(cancel())


class Cursors:
    """A `CursorStore` in memory."""

    def __init__(self, position: TapePosition | None = None) -> None:
        self.saved = [] if position is None else [position]

    async def load(self) -> TapePosition | None:
        return self.saved[-1] if self.saved else None

    async def save(self, position: TapePosition) -> None:
        self.saved.append(position)


def batch(cursor: int, updates: int) -> httpx.Response:
    cancel = {"kind": "cancel", "account_id": str(UUID(int=1)), "venue_client_order_id": "any"}
    body = {"updates": [cancel] * updates, "cursor": cursor, "tape_id": 5}
    return httpx.Response(200, content=json.dumps(body))


class ScriptedSimulator:
    """Answers one poll after another from a script, and then never again."""

    def __init__(self, *answers: httpx.Response) -> None:
        self._answers = list(answers)
        self.polls: list[dict[str, str]] = []

    async def answer(self, request: httpx.Request) -> httpx.Response:
        self.polls.append({k: v for k, v in request.url.params.items() if k != "wait_seconds"})
        if not self._answers:
            await asyncio.Event().wait()
        return self._answers.pop(0)

    def venue(self, cursors: Cursors) -> SimulatorVenue:
        venue = SimulatorVenue("http://simulator.test", cursors)
        venue._http._transport = httpx.MockTransport(self.answer)
        venue._http._mounts = {}
        return venue


def test_the_cursor_is_saved_and_sent_only_once_its_updates_are_dealt_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("meridian.gateway.simulator_venue._SAVE_SECONDS", 0)
    simulator, cursors = ScriptedSimulator(batch(10, 2), batch(20, 1)), Cursors()

    async def follow() -> None:
        async with simulator.venue(cursors) as venue:
            updates = venue.updates()
            await anext(updates)
            await anext(updates)
            assert (simulator.polls, cursors.saved) == ([{}], [])
            await anext(updates)
            assert cursors.saved == [TapePosition(10, 5)]
            assert simulator.polls == [{}, {"after": "10", "tape_id": "5"}]
            await updates.aclose()
            assert venue.waiting_since() is None
        assert cursors.saved == [TapePosition(10, 5)]

    asyncio.run(asyncio.wait_for(follow(), 10))


def test_the_cursor_is_saved_at_most_once_a_second() -> None:
    simulator, cursors = ScriptedSimulator(*(batch(n, 1) for n in range(1, 6))), Cursors()

    async def follow() -> None:
        async with simulator.venue(cursors) as venue:
            updates = venue.updates()
            for _ in range(5):
                await anext(updates)

    asyncio.run(asyncio.wait_for(follow(), 10))

    assert cursors.saved == [TapePosition(1, 5)]
    assert simulator.polls[-1]["after"] == "4"


def test_a_new_gateway_goes_on_from_the_saved_cursor() -> None:
    simulator = ScriptedSimulator(batch(20, 1))

    async def follow() -> None:
        async with simulator.venue(Cursors(TapePosition(10, 5))) as venue:
            await anext(venue.updates())

    asyncio.run(asyncio.wait_for(follow(), 10))

    assert simulator.polls == [{"after": "10", "tape_id": "5"}]


def test_updates_that_come_while_the_cursor_is_saved_count_as_waiting() -> None:
    simulator = ScriptedSimulator(batch(10, 1), batch(20, 1))

    class SlowCursors(Cursors):
        async def save(self, position: TapePosition) -> None:
            await asyncio.sleep(0.2)
            await super().save(position)

    async def follow() -> None:
        async with simulator.venue(SlowCursors()) as venue:
            updates = venue.updates()
            await anext(updates)
            first = venue.waiting_since()
            following = asyncio.ensure_future(anext(updates))
            await asyncio.sleep(0.1)
            assert venue.waiting_since() == first is not None
            await following
            assert venue.waiting_since() == pytest.approx(first, abs=0.1)

    asyncio.run(asyncio.wait_for(follow(), 10))


def test_updates_wait_since_the_answer_before_theirs() -> None:
    simulator = ScriptedSimulator(batch(10, 1), batch(20, 1))

    async def follow() -> None:
        async with simulator.venue(Cursors()) as venue:
            updates = venue.updates()
            assert venue.waiting_since() is None
            started = time.monotonic()
            await anext(updates)
            first = venue.waiting_since()
            assert first is not None
            assert first >= started
            await asyncio.sleep(0.2)

            # It may have come at any time during that.
            await anext(updates)
            second = venue.waiting_since()
            assert second is not None
            assert second == pytest.approx(first, abs=0.1)

            idle = asyncio.ensure_future(anext(updates))
            await asyncio.sleep(0.05)
            assert venue.waiting_since() is None
            idle.cancel()

    asyncio.run(asyncio.wait_for(follow(), 10))
