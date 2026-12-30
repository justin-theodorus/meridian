"""Refuses new submits that the gateway cannot get to soon, before any work on them (ADR 0023).

Only a few submits are worked on at once, each with at most one database connection, so the other
connections are left to fills, acknowledgements, cancels and Kill switches. A few more may wait for
their turn. The rest is told to come back.
"""

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import status
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from starlette.routing import Match, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from meridian.gateway._metrics import SUBMITS_REFUSED
from meridian.telemetry import mark_received, measure_request

SUBMITS_AT_ONCE = 2
"""Half of the database connections (`database.py`)."""
WAITING_SUBMITS = 8
"""Enough for a small burst, and few enough that the last one does not wait for long."""
MAX_WAIT_SECONDS = 1.0
"""Reached only when the submits before it are stuck, as when the database hangs."""
RETRY_AFTER_SECONDS = 1


class SubmitGate:
    """ASGI middleware around the route that takes new Orders. Everything else passes through.

    A refused submit saved nothing, so its Idempotency key stays unused.
    """

    def __init__(self, app: ASGIApp, submit_path: str) -> None:
        self._app = app
        # Only matched against, never called.
        self._submits = Route(submit_path, app, methods=["POST"])
        self._refusal = JSONResponse(
            {"detail": "The gateway is overloaded and took no Order; try again later"},
            status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        )
        self._turns = asyncio.Semaphore(SUBMITS_AT_ONCE)
        self._waiting = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._submits.matches(scope)[0] is not Match.FULL:
            await self._app(scope, receive, send)
            return
        started = mark_received(scope)
        # Read before its turn, so that a client that sends slowly holds up nobody.
        body = await _read_body(receive)
        if body is None:
            return
        if not await self._has_turn():
            await self._refuse(scope, receive, send)
            # Without a span, which costs more than the refusal and crowds out those of Orders.
            measure_request("POST", self._submits.path, self._refusal.status_code, started)
            return
        await self._work_on(scope, _replaying(body, receive), send)

    async def _has_turn(self) -> bool:
        """Wait for a turn, which the caller then has to give back. False means there is none."""
        if self._turns.locked() and self._waiting >= WAITING_SUBMITS:
            return False
        self._waiting += 1
        try:
            async with asyncio.timeout(MAX_WAIT_SECONDS):
                await self._turns.acquire()
        except TimeoutError:
            return False
        finally:
            self._waiting -= 1
        return True

    async def _work_on(self, scope: Scope, receive: Receive, send: Send) -> None:
        is_started = is_answered = False

        async def send_and_release(message: Message) -> None:
            nonlocal is_started, is_answered
            is_started = True
            await send(message)
            # The app returns only after it has sent the Order to its Venue, which takes no turn.
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                is_answered = True
                self._turns.release()

        try:
            await self._app(scope, receive, send_and_release)
        except PoolTimeout:
            # It never got a connection, so nothing was saved, unless it was answered before.
            if is_started:
                raise
            await self._refuse(scope, receive, send)
        finally:
            if not is_answered:
                self._turns.release()

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        SUBMITS_REFUSED.inc()
        await self._refusal(scope, receive, send)


async def _read_body(receive: Receive) -> bytes | None:
    """The whole body, or None if the client left before it was sent."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replaying(body: bytes, receive: Receive) -> Callable[[], Awaitable[Message]]:
    messages: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

    async def replay() -> Message:
        return messages.pop() if messages else await receive()

    return replay
