"""Steps of a load test: put a rate on the stack, let it settle and see what became of it."""

import asyncio
import logging
import math
import os
import platform
import time
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx

from meridian.chaos._bots import cancel
from meridian.chaos._compose import ComposeStack
from meridian.chaos._records import read_database_time
from meridian.chaos._stack import Stack
from meridian.loadtest._accounts import SPARE_ACCOUNTS, BotAccount
from meridian.loadtest._guards import RUNAWAY_FACTOR, Prober, check_limit, order_problems
from meridian.loadtest._measure import (
    acknowledged_at,
    clock_offset,
    fill_delays,
    gateway_p99_at_most_ms,
    spread,
    windows,
)
from meridian.loadtest._records import (
    SERVICES,
    RecordedFill,
    SavedOrder,
    read_ack_counts,
    read_backlog,
    read_cpu_seconds,
    read_fills,
    read_orders,
    read_submit_limit,
    read_venues,
)
from meridian.loadtest._results import LimitCheck, LoadResult, Step, Verdict, judge, knee_of
from meridian.loadtest._traffic import (
    Bots,
    Clock,
    Instruction,
    Submit,
    allow_connections,
    failures,
)

GATEWAY_PORT = 8000
_READY_TIMEOUT_SECONDS = 60
_POLL_SECONDS = 1.0
_SHARE_OF_LIMIT = 0.9
"""Of what the Bots may submit together, for the highest rate of a search that names none."""
_LEAD_SECONDS = 0.5
"""Until the first Order is due, so that the schedule is not late from the start."""
KNEE_PRECISION = 1.1
"""The search ends when the rate that failed is this close to the one that did not."""

logger = logging.getLogger(__name__)


class LoadTestError(Exception):
    """The stack or the plan is not fit for a load test."""


@dataclass(frozen=True, slots=True)
class Plan:
    project: str
    target: str
    accounts: Sequence[BotAccount]
    """The Bots' and, after them, the spare one."""
    instruction: Instruction
    seconds: float
    warm_up_seconds: float
    settle_timeout_seconds: float
    gateway_url: str | None = None
    """Where this machine reaches the gateway, if not where Docker publishes its port."""


@dataclass(frozen=True, slots=True)
class _Session:
    """A stack that takes Orders, and the Bots connected to it."""

    plan: Plan
    stack: Stack
    bots: Bots
    submit_limit: tuple[int, int]
    highest_rate: float

    @property
    def bot_count(self) -> int:
        return len(self.plan.accounts) - SPARE_ACCOUNTS

    @property
    def account_ids(self) -> list[UUID]:
        return [account.id for account in self.plan.accounts]


async def find_gateway(project: str, gateway_url: str | None) -> tuple[Stack, str]:
    stack = await ComposeStack.find(project, SERVICES)
    return stack, gateway_url or f"http://{await stack.address('gateway', GATEWAY_PORT)}"


async def sustain(plan: Plan, rate: float) -> LoadResult:
    """Hold one rate, and attack the submit limit and the isolation meanwhile."""
    started_at = datetime.now(UTC)
    async with _session(plan, rate) as session:
        step = await _step(session, rate, is_guarded=True)
    return _result(plan, session, started_at, [step], is_search=False)


async def find_knee(plan: Plan, first_rate: float, highest_rate: float | None) -> LoadResult:
    """Double the rate until the stack misses the target, then halve the range it is in."""
    started_at = datetime.now(UTC)
    steps: list[Step] = []
    async with _session(plan, highest_rate) as session:
        rate: float | None = first_rate
        while rate is not None:
            steps.append(await _step(session, rate, is_guarded=False))
            rate = next_rate(steps, session.highest_rate)
    return _result(plan, session, started_at, steps, is_search=True)


def next_rate(steps: Sequence[Step], highest_rate: float) -> float | None:
    """The next rate to try, or None if there is nothing more to learn."""
    last = steps[-1]
    if last.settled_after_seconds is None:
        return None
    match judge(steps, last.orders_per_second):
        case Verdict.GENERATOR:
            return None
        case None:
            return last.orders_per_second
    within, missed = knee_of(steps)
    if missed is None:
        rate = min(last.orders_per_second * 2, highest_rate)
        return rate if rate > last.orders_per_second else None
    if within is None:
        return missed / 2 if missed / 2 >= 1 else None
    # Of three digits, which is more than a step can tell apart.
    return None if missed / within <= KNEE_PRECISION else float(f"{(within + missed) / 2:.3g}")


@asynccontextmanager
async def _session(plan: Plan, highest_rate: float | None) -> AsyncIterator[_Session]:
    """Connect the Bots, for rates up to `highest_rate` or as high as their submit limits allow."""
    stack, gateway_url = await find_gateway(plan.project, plan.gateway_url)
    account_ids = [account.id for account in plan.accounts]
    venues = await read_venues(stack, account_ids)
    if set(venues) != set(account_ids) or set(venues.values()) != {"simulator"}:
        raise LoadTestError(
            "the Accounts must all be of this project's gateway and routed to the Simulator"
        )
    limit, window_seconds = submit_limit = await read_submit_limit(stack)
    bot_count = len(plan.accounts) - SPARE_ACCOUNTS
    allowed_rate = bot_count * limit / window_seconds
    if highest_rate is None:
        highest_rate = _SHARE_OF_LIMIT * allowed_rate
    if highest_rate >= allowed_rate:
        raise LoadTestError(
            f"{bot_count} Bots cannot submit {highest_rate:g} Orders a second within their submit "
            f"limit of {limit} in {window_seconds} s each; provision more Bots or lower the rate"
        )
    runaway_rate = RUNAWAY_FACTOR * limit / window_seconds
    allow_connections(len(plan.accounts), highest_rate + runaway_rate)
    async with Bots(gateway_url, plan.accounts, plan.instruction, Clock()) as bots:
        session = _Session(plan, stack, bots, submit_limit, highest_rate)
        await _wait_until_trading(session)
        if await _settle(session) is None:
            raise LoadTestError("the stack is still busy with earlier Orders of these Accounts")
        yield session


@dataclass(frozen=True, slots=True)
class _Usage:
    """Counters that only grow, read before and after a step."""

    acks: dict[float, float]
    """The gateway's own histogram."""
    cpu_seconds: dict[str, float]


@dataclass(frozen=True, slots=True)
class _Load:
    """Everything a step sent, once all of it is answered."""

    submits: list[Submit]
    runaway: list[Submit]
    prober: Prober | None


async def _step(session: _Session, rate: float, *, is_guarded: bool) -> Step:
    plan, stack, bots = session.plan, session.stack, session.bots
    logger.info("%g Orders per second for %g s", rate, plan.seconds)
    since = await read_database_time(stack)
    before = _Usage(await read_ack_counts(stack), await _cpu_seconds(stack))
    began = time.monotonic()
    start_at = bots.clock.now() + _LEAD_SECONDS
    load = await _put_load(session, rate, start_at, is_guarded=is_guarded)
    elapsed = time.monotonic() - began
    # Before settling, which is not the load, while the histogram needs the last acks.
    cpu_seconds = await _cpu_seconds(stack)
    settled_after = await _settle(session)
    after = _Usage(await read_ack_counts(stack), cpu_seconds)
    saved = await read_orders(stack, session.account_ids, since)
    fills = await read_fills(stack, session.account_ids, since)

    orders = {order.idempotency_key: order for order in saved}
    step = _measured(plan, rate, start_at + plan.warm_up_seconds, load.submits, orders, fills)
    limit, problems = _check(session, load, orders)
    if settled_after is None:
        problems.append(f"the stack did not settle in {plan.settle_timeout_seconds:g} s")
    return step.model_copy(
        update={
            "gateway_p99_at_most_ms": gateway_p99_at_most_ms(before.acks, after.acks),
            "cpus_used": {
                name: round((seconds - before.cpu_seconds[name]) / elapsed, 2)
                for name, seconds in after.cpu_seconds.items()
            },
            "settled_after_seconds": settled_after,
            "limit": limit,
            "isolation": None if load.prober is None else load.prober.result(),
            "problems": problems,
        }
    )


async def _cpu_seconds(stack: Stack) -> dict[str, float]:
    return {**await read_cpu_seconds(stack), "generator": time.process_time()}


def _measured(
    plan: Plan,
    rate: float,
    start_at: float,
    submits: Sequence[Submit],
    orders: Mapping[str, SavedOrder],
    fills: Sequence[RecordedFill],
) -> Step:
    """The latencies of what was due from `start_at` on, which is after the warm-up."""
    offset = clock_offset(submits)
    measured = [each for each in submits if each.due_at >= start_at]
    acknowledged = acknowledged_at(measured, orders, offset)
    # Those of the warm-up count here, as those of the last moments do not.
    acks = sum(
        start_at <= ack < start_at + plan.seconds
        for ack in acknowledged_at(submits, orders, offset)
    )
    refused = [each for each in measured if each.is_refused]
    due = [each.due_at for each in measured]
    sent = [each.sent_at or each.due_at for each in measured]
    return Step(
        orders_per_second=rate,
        seconds=plan.seconds,
        warm_up_seconds=plan.warm_up_seconds,
        due=len(measured),
        acks_per_second=round(acks / plan.seconds, 1),
        order_to_ack=spread(_since(due, acknowledged)),
        order_to_ack_from_send=spread(_since(sent, acknowledged)),
        order_to_answer=spread([_answer_seconds(each) for each in measured]),
        send_delay=spread(_since(due, sent)),
        order_to_ack_of_acknowledged=spread(
            [seconds for seconds in _since(due, acknowledged) if math.isfinite(seconds)]
        ),
        refused_per_second=round(len(refused) / plan.seconds, 1),
        send_to_refusal=spread(
            [
                each.answered_at - each.sent_at
                for each in refused
                if each.answered_at is not None and each.sent_at is not None
            ]
        ),
        fill_delay=spread(fill_delays(measured, orders, fills)),
        failures=failures(measured),
        resent=sum(each.is_resent for each in measured),
        orders_by_status=_by_status(measured, orders),
        clock_offset=offset,
        windows=windows(measured, acknowledged, start_at, plan.seconds),
    )


def _check(
    session: _Session, load: _Load, orders: Mapping[str, SavedOrder]
) -> tuple[LimitCheck | None, list[str]]:
    accounts = session.plan.accounts
    bot_ids = {account.id for account in accounts[: session.bot_count]}
    problems = order_problems([*load.submits, *load.runaway], orders, bot_ids)
    if load.prober is None:
        return None, problems
    of_runaway = [order for order in orders.values() if order.account_id == accounts[-1].id]
    limit, limit_problems = check_limit(load.runaway, of_runaway, *session.submit_limit)
    return limit, [*problems, *limit_problems, *load.prober.problems()]


async def _put_load(session: _Session, rate: float, start_at: float, *, is_guarded: bool) -> _Load:
    bots = session.bots
    seconds = session.plan.warm_up_seconds + session.plan.seconds
    key_prefix = f"load-{uuid4().hex[:12]}"
    load = bots.submit_on_schedule(
        range(session.bot_count), rate, start_at, seconds, f"{key_prefix}-bot"
    )
    if not is_guarded:
        return _Load(await load, [], None)
    limit, window_seconds = session.submit_limit
    spare = range(session.bot_count, session.bot_count + 1)
    prober = Prober(bots, f"{key_prefix}-probe")
    probing = asyncio.create_task(prober.run())
    try:
        submits, runaway = await asyncio.gather(
            load,
            bots.submit_on_schedule(
                spare,
                RUNAWAY_FACTOR * limit / window_seconds,
                start_at,
                seconds,
                f"{key_prefix}-runaway",
            ),
        )
        if probing.done():
            probing.result()
    finally:
        probing.cancel()
        with suppress(asyncio.CancelledError):
            await probing
    return _Load(submits, runaway, prober)


async def _wait_until_trading(session: _Session) -> None:
    """Submit for the spare Account until an Order ends without a rejection.

    The Simulator rejects Orders until it has a current book.
    """
    spare = session.bot_count
    account_id = session.plan.accounts[spare].id
    http = session.bots.client(spare)
    deadline = time.monotonic() + _READY_TIMEOUT_SECONDS
    status = "no answer"
    while time.monotonic() < deadline:
        with suppress(httpx.TransportError):
            key = f"load-ready-{uuid4()}"
            response = await session.bots.post_order(spare, account_id, key, "BUY")
            status = f"HTTP {response.status_code}"
            if response.status_code == httpx.codes.CREATED:
                await asyncio.sleep(_POLL_SECONDS)
                listed = await http.get(f"/v1/accounts/{account_id}/orders", params={"limit": 1})
                [latest] = listed.raise_for_status().json()
                status = f"{latest['status']} {latest['reason'] or ''}".strip()
                if latest["status"] in ("FILLED", "EXPIRED"):
                    return
        await asyncio.sleep(_POLL_SECONDS)
    raise LoadTestError(f"the stack takes no Orders; the last try ended with: {status}")


async def _settle(session: _Session) -> float | None:
    """Wait until every Order has ended and every fill is booked. None if that takes too long.

    An Order whose send got no answer stays open until its cancel, so those that are stuck are
    canceled. Two looks must find nothing new, because submits that their Bots gave up on can still
    wait inside the gateway, where no database shows them.
    """
    plan, stack, bots = session.plan, session.stack, session.bots
    bot_of = {account.id: number for number, account in enumerate(plan.accounts)}
    began = time.monotonic()
    seen: dict[UUID, UUID] = {}
    quiet: tuple[int, float] | None = None
    """The number of Orders when nothing was left to do, and since when."""
    while (waited := time.monotonic() - began) < plan.settle_timeout_seconds:
        backlog = await read_backlog(stack, session.account_ids)
        if not backlog.is_empty:
            quiet = None
        elif quiet is not None and quiet[0] == backlog.orders:
            return round(quiet[1], 1)
        else:
            quiet = (backlog.orders, waited)
        stuck = backlog.oldest_open.items() & seen.items()
        for order_id, account_id in stuck:
            await cancel(bots.client(bot_of[account_id]), account_id, order_id)
        seen = backlog.oldest_open
        await asyncio.sleep(_POLL_SECONDS)
    return None


def _since(moments: Sequence[float], acknowledged: Sequence[float]) -> list[float]:
    return [ack - moment for moment, ack in zip(moments, acknowledged, strict=True)]


def _answer_seconds(submit: Submit) -> float:
    if submit.answered_at is None or submit.failure is not None:
        return math.inf
    return submit.answered_at - submit.due_at


def _by_status(submits: Sequence[Submit], orders: Mapping[str, SavedOrder]) -> dict[str, int]:
    saved = (orders.get(each.idempotency_key) for each in submits)
    return dict(sorted(Counter("none" if each is None else each.status for each in saved).items()))


def _result(
    plan: Plan, session: _Session, started_at: datetime, steps: list[Step], *, is_search: bool
) -> LoadResult:
    return LoadResult(
        target=plan.target,
        machine=platform.platform(),
        cpus=os.cpu_count() or 0,
        started_at=started_at,
        ended_at=datetime.now(UTC),
        bots=session.bot_count,
        is_search=is_search,
        steps=steps,
    )
