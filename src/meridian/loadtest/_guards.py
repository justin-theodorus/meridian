"""Attacks the submit limit and the isolation of Accounts while the load is on.

Both are answered by the same process and the same pool of connections as the load, whose
transactions each carry the Account they may see. A mix-up would show only here.
"""

import asyncio
import math
import random
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from uuid import UUID, uuid4

import httpx

from meridian.loadtest._records import SavedOrder
from meridian.loadtest._results import IsolationCheck, LimitCheck
from meridian.loadtest._traffic import Bots, Submit

RUNAWAY_FACTOR = 2
"""How many times faster than its limit refills the runaway Bot submits."""
_PROBE_SECONDS = 1.0
_LIMITED = f"HTTP {httpx.codes.TOO_MANY_REQUESTS}"


class Prober:
    """Lets one Bot after another reach for another's Account, about once a second."""

    def __init__(self, bots: Bots, key_prefix: str) -> None:
        self._bots = bots
        self._key_prefix = key_prefix
        self._refused = 0
        self._own_reads = 0
        self._unanswered = 0
        self.breaches: list[str] = []

    async def run(self) -> None:
        """Until it is canceled."""
        while True:
            thief, victim = random.sample(range(len(self._bots.accounts)), 2)
            await self._reach_for(thief, victim)
            await self._read_own(thief)
            await asyncio.sleep(_PROBE_SECONDS)

    def result(self) -> IsolationCheck:
        return IsolationCheck(
            refused=self._refused, own_reads=self._own_reads, unanswered=self._unanswered
        )

    def problems(self) -> list[str]:
        untested = not (self._refused and self._own_reads)
        return [*self.breaches, *(["no probe of the isolation got an answer"] if untested else [])]

    async def _reach_for(self, thief: int, victim: int) -> None:
        account_id = self._bots.accounts[victim].id
        path = f"/v1/accounts/{account_id}"
        http = self._bots.client(thief)
        # One that exists, once the victim has any.
        order_id = self._bots.latest_orders.get(account_id) or uuid4()
        key = f"{self._key_prefix}-{uuid4()}"
        requests: tuple[tuple[str, Callable[[], Awaitable[httpx.Response]]], ...] = (
            ("read an Account", lambda: http.get(path)),
            ("list the Orders", lambda: http.get(f"{path}/orders")),
            ("submit an Order", lambda: self._bots.post_order(thief, account_id, key, "BUY")),
            ("cancel an Order", lambda: http.delete(f"{path}/orders/{order_id}")),
        )
        for what, request in requests:
            try:
                response = await request()
            except httpx.TransportError:
                self._unanswered += 1
                continue
            if response.status_code == httpx.codes.NOT_FOUND:
                self._refused += 1
            elif response.is_server_error:
                self._unanswered += 1
            else:
                self.breaches.append(
                    f"another Bot's Account let a Bot {what}: HTTP {response.status_code}"
                )

    async def _read_own(self, bot: int) -> None:
        account_id = self._bots.accounts[bot].id
        try:
            response = await self._bots.client(bot).get(f"/v1/accounts/{account_id}/orders")
        except httpx.TransportError:
            self._unanswered += 1
            return
        if not response.is_success:
            self._unanswered += 1
            return
        self._own_reads += 1
        listed = [UUID(order["id"]) for order in response.json()]
        if any(self._bots.owners.get(order_id, account_id) != account_id for order_id in listed):
            self.breaches.append("a Bot was shown Orders of another's Account")


def check_limit(
    submits: Sequence[Submit], saved: Sequence[SavedOrder], limit: int, window_seconds: int
) -> tuple[LimitCheck, list[str]]:
    """Compare what one Account got in with what its submit limit allows."""
    # By when the gateway got to them, which can be long after a Bot gave up on the answer.
    saved_at = [each.created_at for each in saved] or [0.0]
    refill = limit / window_seconds
    found = LimitCheck(
        sent=len(submits),
        saved=len(saved),
        refused=sum(each.failure == _LIMITED for each in submits),
        # A second more, because an Order is counted some time after its transaction began.
        allowed=limit + math.ceil((max(saved_at) - min(saved_at) + 1) * refill),
    )
    problems = []
    if found.saved > found.allowed:
        problems.append(f"an Account got {found.saved} Orders in and may have {found.allowed}")
    if not found.refused:
        problems.append(
            "the submit limit never refused the Bot that broke it, so the run does not show that "
            "it holds: use more seconds, or a rate that the stack sustains"
        )
    return found, problems


def order_problems(
    submits: Sequence[Submit], orders: Mapping[str, SavedOrder], accounts: Collection[UUID]
) -> list[str]:
    """Whether each submit became at most one Order, in the Account of the Bot that sent it."""
    by_key = {each.idempotency_key: each for each in submits}
    lost = sum(
        each.order_id is not None
        and ((order := orders.get(each.idempotency_key)) is None or order.id != each.order_id)
        for each in submits
    )
    foreign = [order for key, order in orders.items() if key not in by_key]
    misplaced = sum(
        order.account_id != by_key[key].account_id for key, order in orders.items() if key in by_key
    )
    # A first try whose connection closed may have been saved all the same.
    refused = sum(
        each.is_refused and not each.is_resent and each.idempotency_key in orders
        for each in submits
    )
    limited = sum(each.failure == _LIMITED for each in submits if each.account_id in accounts)
    return [
        *([f"{lost} Orders were confirmed to their Bots and are gone"] if lost else []),
        *([f"{refused} submits were refused for overload and saved"] if refused else []),
        *([f"{misplaced} Orders are in the Account of another Bot"] if misplaced else []),
        *(
            [f"{len(foreign)} Orders were submitted by something other than this run's Bots"]
            if foreign
            else []
        ),
        *([f"{limited} submits of Bots within their submit limit got HTTP 429"] if limited else []),
    ]
