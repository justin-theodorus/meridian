"""How long the gateway's Simulator adapter waits for a connection and for an answer."""

import asyncio
import time

import httpx
import pytest

from meridian.gateway.simulator_venue import SimulatorVenue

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
