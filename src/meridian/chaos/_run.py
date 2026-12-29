"""One chaos run: trade, break and repair the stack, let it settle, then check everything."""

import asyncio
import logging
import platform
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from meridian.chaos._bots import Bots, ChaosAccount, Pace, cancel, http_client
from meridian.chaos._checks import (
    duplicate_fills,
    fault_problems,
    order_problems,
    reconciliation_differences,
    seconds_to_recover,
    simulator_differences,
    under_way,
)
from meridian.chaos._records import (
    GatewayRecords,
    LedgerRecords,
    OrderRecord,
    read_database_time,
    read_gateway,
    read_known_accounts,
    read_ledger,
    read_simulator,
)
from meridian.chaos._results import FaultResult, RunResult
from meridian.chaos._scenarios import SCENARIOS, Fault, Target
from meridian.chaos._stack import Stack
from meridian.chaos._toxiproxy import BOTS_PROXY, Toxiproxy
from meridian.ledger import Reconciliation

SERVICES = (
    *("gateway", "gateway-db", "gateway-relay", "ledger", "ledger-api", "ledger-db"),
    *("redpanda", "simulator"),
)
_TOXIPROXY = "toxiproxy"
_TOXIPROXY_API_PORT = 8474
_TOXIPROXY_GATEWAY_PORT = 8000
_GATEWAY_PORT = 8000
WARM_UP_TIMEOUT_SECONDS = 60
_WARM_UP_ORDERS_PER_BOT = 3
RECOVERY_TIMEOUT_SECONDS = 120
"""How long a round goes on for a Venue that has not recovered."""
_RECOVERY_POLL_SECONDS = 1
SETTLE_TIMEOUT_SECONDS = 180
_SETTLE_POLL_SECONDS = 2
# The gateway makes three comparisons, each of which reads the testnet's whole trade history.
_RECONCILIATION_TIMEOUT_SECONDS = 120
_TIMEOUT_SECONDS = 30
_RECONCILIATION_TRIES = 5
_RECONCILIATION_RETRY_SECONDS = 15

_RECONCILIATION = TypeAdapter(Reconciliation)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Plan:
    find_stack: Callable[[Collection[str]], Awaitable[Stack]]
    """Finds the running stack to break, given the services it must have."""
    target: str
    accounts: Sequence[ChaosAccount]
    pace: Pace
    rounds: int
    trade_seconds: float
    """How long to trade in each round once every Venue has recovered."""
    gateway_url: str | None = None
    """Where this machine reaches the gateway, if not where the stack publishes its port."""


async def run_scenario(name: str, plan: Plan) -> RunResult:
    """Run one scenario and its checks. The stack is repaired however this ends."""
    scenario = SCENARIOS[name]
    services = (*SERVICES, _TOXIPROXY) if scenario.needs_toxiproxy else SERVICES
    stack = await plan.find_stack(services)
    offset = await _database_clock_offset(stack)
    gateway_url = plan.gateway_url or f"http://{await stack.address('gateway', _GATEWAY_PORT)}"
    if not scenario.needs_toxiproxy:
        target = Target(stack, Bots(gateway_url, plan.accounts, plan.pace), None, offset)
        return await _run(name, plan, target, gateway_url)
    api = await stack.address(_TOXIPROXY, _TOXIPROXY_API_PORT)
    bots_url = f"http://{await stack.address(_TOXIPROXY, _TOXIPROXY_GATEWAY_PORT)}"
    async with Toxiproxy(f"http://{api}") as toxiproxy:
        if BOTS_PROXY not in await toxiproxy.proxies():
            raise ValueError(f"Toxiproxy has no proxy named {BOTS_PROXY}")
        target = Target(stack, Bots(bots_url, plan.accounts, plan.pace), toxiproxy, offset)
        return await _run(name, plan, target, gateway_url)


@dataclass(frozen=True, slots=True)
class _Round:
    faults: Sequence[Fault]
    ended_at: datetime
    """By the stack's clock."""


@dataclass(frozen=True, slots=True)
class _Findings:
    orders: Sequence[OrderRecord] = ()
    """Those of this run."""
    fills: int = 0
    faults: list[FaultResult] = field(default_factory=list)
    duplicate_fills: list[str] = field(default_factory=list)
    differences: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


async def _run(name: str, plan: Plan, target: Target, gateway_url: str) -> RunResult:
    venues = await _require_own_accounts(target.stack, gateway_url, plan.accounts)
    started_at = datetime.now(UTC)
    rounds, problems = await _trade(name, plan, target, venues)
    try:
        findings = await _check(target, gateway_url, plan.accounts, venues, rounds, started_at)
    except Exception as error:
        # A run that could not be checked is recorded too, as failed.
        logger.exception("The checks after the scenario %s did not go through", name)
        findings = _Findings(problems=[_failure("the checks", error)])
    return RunResult(
        scenario=name,
        target=plan.target,
        machine=platform.platform(),
        started_at=started_at,
        ended_at=datetime.now(UTC),
        venues=sorted(set(venues.values())),
        bots=len(plan.accounts) * plan.pace.bots_per_account,
        submits=len(target.bots.submits),
        orders=len(findings.orders),
        orders_by_status=dict(sorted(Counter(order.status for order in findings.orders).items())),
        fills=findings.fills,
        faults=findings.faults,
        duplicate_fills=findings.duplicate_fills,
        differences=findings.differences,
        problems=[*problems, *findings.problems],
    )


async def _require_own_accounts(
    stack: Stack, gateway_url: str, accounts: Sequence[ChaosAccount]
) -> dict[UUID, str]:
    """Return each Account's Venue, before anything is traded or broken.

    The keys work only at the gateway that has the Accounts, so a gateway URL of another stack than
    the one to break is refused here.
    """
    known = await read_known_accounts(stack, [account.id for account in accounts])
    if foreign := [str(account.id) for account in accounts if account.id not in known]:
        raise ValueError(f"the stack's gateway has no Account {', '.join(foreign)}")
    return await _venues(gateway_url, accounts)


async def _trade(
    name: str, plan: Plan, target: Target, venues: Mapping[UUID, str]
) -> tuple[list[_Round], list[str]]:
    """Strike every round while the Bots trade. Returns the rounds, and why it ended early if so."""
    rounds: list[_Round] = []
    try:
        async with target.bots.running():
            try:
                await _warm_up(target.bots, len(plan.accounts) * plan.pace.bots_per_account)
                for round_number in range(plan.rounds):
                    logger.info("%s: round %d of %d", name, round_number + 1, plan.rounds)
                    faults = await SCENARIOS[name].strike(target, round_number)
                    try:
                        await _await_recovery(target, faults, venues)
                        await asyncio.sleep(plan.trade_seconds)
                    finally:
                        rounds.append(_Round(faults, target.now()))
            finally:
                await _repair(target)
            await target.bots.stop()
    except Exception as error:
        # The checks matter most when something went wrong.
        logger.exception("The scenario %s did not go through", name)
        return rounds, [_failure("the scenario", error)]
    return rounds, []


async def _await_recovery(
    target: Target, faults: Sequence[Fault], venues: Mapping[UUID, str]
) -> None:
    """Let the Bots trade until every Venue has recovered from the faults, or time is up.

    A Simulator that has started again rejects Orders until it has a current book.
    """
    deadline = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
    while True:
        target.bots.raise_failure()
        gateway = await read_gateway(target.stack, venues)
        ledger = await read_ledger(target.stack, venues)
        round_so_far = _Round(faults, target.now())
        results = _fault_results(round_so_far, gateway, ledger, venues)
        if all(result.recovery_seconds is not None for result in results):
            return
        if time.monotonic() > deadline:
            waiting = {venue for result in results for venue in result.unrecovered_venues}
            logger.warning("Not recovered in time: %s", ", ".join(sorted(waiting)))
            return
        await asyncio.sleep(_RECOVERY_POLL_SECONDS)


async def _check(
    target: Target,
    gateway_url: str,
    accounts: Sequence[ChaosAccount],
    venues: Mapping[UUID, str],
    rounds: Sequence[_Round],
    started_at: datetime,
) -> _Findings:
    """Let the stack settle, then compare everything the gateway, the Ledger and the Venues say."""
    account_ids = [account.id for account in accounts]
    is_settled = await _settle(target.stack, gateway_url, accounts)
    gateway = await read_gateway(target.stack, account_ids)
    ledger = await read_ledger(target.stack, account_ids)
    audit = await read_simulator(target.stack, account_ids)
    differences: list[str] = []
    for account in accounts:
        if venues[account.id] == "simulator":
            found = simulator_differences(account.id, gateway, ledger, audit)
        else:
            found = reconciliation_differences(await _reconcile(gateway_url, account))
        differences += [f"Account {account.id}: {each}" for each in found]

    submits = target.bots.submits
    keys = {submit.idempotency_key for submit in submits}
    orders = [each for each in gateway.orders if each.idempotency_key in keys]
    ids = {order.id for order in orders}
    results = [
        result for each in rounds for result in _fault_results(each, gateway, ledger, venues)
    ]
    return _Findings(
        orders=orders,
        fills=sum(fill.order_id in ids for fill in gateway.fills),
        faults=results,
        duplicate_fills=duplicate_fills(gateway, ledger, audit),
        differences=differences,
        problems=[
            *([] if is_settled else [f"the stack did not settle in {SETTLE_TIMEOUT_SECONDS} s"]),
            *order_problems(gateway.orders, submits, started_at + target.clock_offset),
            *fault_problems(results),
        ],
    )


def _failure(what: str, error: Exception) -> str:
    # Its text can hold an address or a record, and the results may be published.
    return f"{what} did not go through: {type(error).__name__}, which the log explains"


def _fault_results(
    of_round: _Round, gateway: GatewayRecords, ledger: LedgerRecords, venues: Mapping[UUID, str]
) -> list[FaultResult]:
    records = (gateway.orders, gateway.fills, ledger.fills)
    return [
        FaultResult(
            what=fault.what,
            struck_at=fault.struck_at,
            orders_under_way=len(under_way(*records, fault.struck_at)),
            recovery_seconds_by_venue=seconds_to_recover(
                *records, set(venues.values()), fault.repaired_at, of_round.ended_at
            ),
        )
        for fault in of_round.faults
    ]


async def _database_clock_offset(stack: Stack) -> timedelta:
    """How far the stack's clock is ahead of this machine's, which may be another one's."""
    before = datetime.now(UTC)
    theirs = await read_database_time(stack)
    after = datetime.now(UTC)
    return theirs - (before + (after - before) / 2)


async def _warm_up(bots: Bots, count: int) -> None:
    async with asyncio.timeout(WARM_UP_TIMEOUT_SECONDS):
        while bots.answered < count * _WARM_UP_ORDERS_PER_BOT:
            bots.raise_failure()
            await asyncio.sleep(0.1)


async def _repair(target: Target) -> None:
    if target.toxiproxy is not None:
        await target.toxiproxy.repair_all()
    await target.stack.repair_all()


async def _settle(stack: Stack, gateway_url: str, accounts: Sequence[ChaosAccount]) -> bool:
    """Cancel what is open until every Order has ended and every fill is booked."""
    account_ids = [account.id for account in accounts]
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        gateway = await read_gateway(stack, account_ids)
        ledger = await read_ledger(stack, account_ids)
        still_open = {order.id: order.account_id for order in gateway.orders if not order.is_final}
        if (
            not still_open
            and not gateway.unpublished
            and {fill.venue_fill_id for fill in gateway.fills}
            <= {fill.venue_fill_id for fill in ledger.fills}
        ):
            return True
        await _cancel(gateway_url, accounts, still_open)
        await asyncio.sleep(_SETTLE_POLL_SECONDS)
    return False


async def _cancel(
    gateway_url: str, accounts: Sequence[ChaosAccount], orders: dict[UUID, UUID]
) -> None:
    for account in accounts:
        async with http_client(gateway_url, account, _TIMEOUT_SECONDS) as http:
            for order_id, account_id in orders.items():
                if account_id == account.id:
                    await cancel(http, account_id, order_id)


async def _venues(gateway_url: str, accounts: Collection[ChaosAccount]) -> dict[UUID, str]:
    venues = {}
    for account in accounts:
        async with http_client(gateway_url, account, _TIMEOUT_SECONDS) as http:
            answer = (await http.get(f"/v1/accounts/{account.id}")).raise_for_status()
            venues[account.id] = str(answer.json()["venue"])
    return venues


async def _reconcile(gateway_url: str, account: ChaosAccount) -> Reconciliation:
    async with http_client(gateway_url, account, _RECONCILIATION_TIMEOUT_SECONDS) as http:
        for tries_left in reversed(range(_RECONCILIATION_TRIES)):
            response = await http.post(f"/v1/accounts/{account.id}/reconciliations")
            # The testnet does not answer, or too many Reconciliations were made just now.
            is_passing = response.status_code in (
                httpx.codes.SERVICE_UNAVAILABLE,
                httpx.codes.TOO_MANY_REQUESTS,
            )
            if not (is_passing and tries_left):
                break
            await asyncio.sleep(_RECONCILIATION_RETRY_SECONDS)
        return _RECONCILIATION.validate_json(response.raise_for_status().content)
