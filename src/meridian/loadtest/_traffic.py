"""Bots that submit on a fixed schedule, which never waits for an answer.

A submit that is due while earlier ones are still unanswered is sent all the same, and its latency
counts from when it was due. A generator that waited instead would send less whenever the gateway
is slow, and leave the waiting out of its numbers (coordinated omission).
"""

import asyncio
import resource
import ssl
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx

from meridian.loadtest._accounts import BotAccount

SUBMIT_TIMEOUT_SECONDS = 10
REFUSED = "refused for overload"
# Less than the 5 seconds after which uvicorn closes an idle connection.
_KEEPALIVE_SECONDS = 4.5
_SPARE_FILES = 200
_CONNECTION_LOST = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)


@dataclass(slots=True)
class Submit:
    """One Order that was due. Times are seconds since the epoch by this machine's clock."""

    account_id: UUID
    idempotency_key: str
    due_at: float
    sent_at: float | None = None
    answered_at: float | None = None
    order_id: UUID | None = None
    created_at: float | None = None
    """When the gateway's database began to save the Order, by the database's clock."""
    failure: str | None = None
    """Why there is no Order that the gateway will send, as far as the Bot was told."""
    is_resent: bool = False

    @property
    def is_refused(self) -> bool:
        """Whether the gateway was overloaded and took no Order."""
        return self.failure == REFUSED


@dataclass(frozen=True, slots=True)
class Instruction:
    """What every Order of the load test asks for: a market Order of one size."""

    symbol: str
    quantity: str


class Clock:
    """Seconds since the epoch, but steady: a correction of the system's clock does not move it."""

    def __init__(self) -> None:
        self._offset = time.time() - time.perf_counter()

    def now(self) -> float:
        return time.perf_counter() + self._offset


class Bots:
    """One HTTP client per Bot, each with its own connections and API key."""

    def __init__(
        self,
        gateway_url: str,
        accounts: Sequence[BotAccount],
        instruction: Instruction,
        clock: Clock,
    ) -> None:
        self.accounts = accounts
        self.clock = clock
        self.owners: dict[UUID, UUID] = {}
        """The Account of every Order the gateway confirmed."""
        self.latest_orders: dict[UUID, UUID] = {}
        """The last of them of each Account."""
        self._instruction = instruction
        # Shared, because loading the certificates takes each client some 20 ms.
        tls = ssl.create_default_context()
        self._clients = [
            httpx.AsyncClient(
                base_url=gateway_url,
                headers={"Authorization": f"Bearer {account.api_key.get_secret_value()}"},
                timeout=SUBMIT_TIMEOUT_SECONDS,
                limits=httpx.Limits(keepalive_expiry=_KEEPALIVE_SECONDS),
                verify=tls,
                trust_env=False,
            )
            for account in accounts
        ]

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        for client in self._clients:
            await client.aclose()

    def client(self, bot: int) -> httpx.AsyncClient:
        return self._clients[bot]

    async def submit_on_schedule(
        self, bots: range, rate: float, start_at: float, seconds: float, key_prefix: str
    ) -> list[Submit]:
        """Submit `rate` Orders a second, evenly spaced and by one Bot after another.

        Returns once each has its answer or has run out of time.
        """
        submits: list[Submit] = []
        under_way: set[asyncio.Task[None]] = set()
        for number in range(round(rate * seconds)):
            bot = bots[number % len(bots)]
            turn = number // len(bots)
            submit = Submit(
                self.accounts[bot].id, f"{key_prefix}-{bot}-{turn}", start_at + number / rate
            )
            submits.append(submit)
            # Sleeps for no time when it is behind, so that answers are still read.
            await asyncio.sleep(max(0.0, submit.due_at - self.clock.now()))
            # Half of the Bots begin with a sale, so that both sides are always there.
            side = "BUY" if (bot + turn) % 2 == 0 else "SELL"
            task = asyncio.create_task(self._send(bot, submit, side))
            under_way.add(task)
            task.add_done_callback(under_way.discard)
        await asyncio.gather(*under_way)
        return submits

    async def _send(self, bot: int, submit: Submit, side: str) -> None:
        order = (bot, submit.account_id, submit.idempotency_key, side)
        submit.sent_at = self.clock.now()
        try:
            try:
                response = await self.post_order(*order)
            except _CONNECTION_LOST:
                # Safe to repeat with the same Idempotency key, and what the Bot SDK does.
                submit.is_resent = True
                response = await self.post_order(*order)
        except httpx.TimeoutException:
            submit.failure = "no answer in time"
            return
        except httpx.TransportError as error:
            submit.failure = type(error).__name__
            return
        submit.answered_at = self.clock.now()
        # Not sent again, because the schedule fixes the rate. Without the header, a 503 means
        # something else, such as that no Simulator is connected.
        if (
            response.status_code == httpx.codes.SERVICE_UNAVAILABLE
            and "Retry-After" in response.headers
        ):
            submit.failure = REFUSED
            return
        if response.status_code != httpx.codes.CREATED:
            submit.failure = f"HTTP {response.status_code}"
            return
        saved = response.json()
        submit.order_id = UUID(saved["id"])
        submit.created_at = datetime.fromisoformat(saved["created_at"]).timestamp()
        self.owners[submit.order_id] = submit.account_id
        self.latest_orders[submit.account_id] = submit.order_id
        if saved["status"] == "REJECTED":
            submit.failure = "rejected by the gateway"

    async def post_order(
        self, bot: int, account_id: UUID, idempotency_key: str, side: str
    ) -> httpx.Response:
        body = {
            "symbol": self._instruction.symbol,
            "side": side,
            "type": "MARKET",
            "quantity": self._instruction.quantity,
        }
        return await self._clients[bot].post(
            f"/v1/accounts/{account_id}/orders",
            json=body,
            headers={"Idempotency-Key": idempotency_key},
        )


def failures(submits: Sequence[Submit]) -> dict[str, int]:
    """Refusals for overload are not among them."""
    return dict(
        Counter(
            each.failure for each in submits if each.failure is not None and not each.is_refused
        )
    )


def allow_connections(
    bots: int,
    rate: float,
    get_limits: Callable[[], tuple[int, int]] = lambda: resource.getrlimit(resource.RLIMIT_NOFILE),
) -> None:
    """Raise this process's limit of open files to what the schedule may need.

    If the gateway stops answering, a new connection is opened for every submit until they time out.
    """
    needed = bots + round(rate * SUBMIT_TIMEOUT_SECONDS) + _SPARE_FILES
    soft, hard = get_limits()
    if soft != resource.RLIM_INFINITY and soft < needed:
        if hard != resource.RLIM_INFINITY and hard < needed:
            raise ValueError(f"this needs {needed} open files and the limit is {hard}: ulimit -Hn")
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
