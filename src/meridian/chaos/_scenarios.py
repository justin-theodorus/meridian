"""The faults. Each scenario breaks the stack once per round and repairs it again."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from meridian.chaos._bots import Bots
from meridian.chaos._stack import Stack
from meridian.chaos._toxiproxy import Direction, Toxiproxy

OUTAGE_SECONDS = 3.0
_FREEZE_SECONDS = 1.0
"""How long submits pile up in front of the frozen Simulator before the gateway dies too."""
_CUT_SECONDS = 5.0
_PAUSE_BETWEEN_CUTS_SECONDS = 2.0
_DELAY_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class Fault:
    what: str
    struck_at: datetime
    """By when it had fully struck, by the stack's clock."""
    repaired_at: datetime
    """When the repair began."""


@dataclass(frozen=True, slots=True)
class Target:
    """What a scenario acts on."""

    stack: Stack
    bots: Bots
    toxiproxy: Toxiproxy | None
    clock_offset: timedelta
    """How far the stack's clock is ahead of this machine's, which may be another one's."""

    def now(self) -> datetime:
        return datetime.now(UTC) + self.clock_offset

    @property
    def network(self) -> Toxiproxy:
        if self.toxiproxy is None:
            raise RuntimeError("this scenario needs Toxiproxy")
        return self.toxiproxy


@dataclass(frozen=True, slots=True)
class Scenario:
    summary: str
    strike: Callable[[Target, int], Awaitable[list[Fault]]]
    """Break and repair the stack, given the number of the round from 0."""
    needs_toxiproxy: bool = False


def _kill(service: str) -> Callable[[Target, int], Awaitable[list[Fault]]]:
    async def strike(target: Target, _: int) -> list[Fault]:
        async with target.bots.mid_order():
            await target.stack.kill(service)
        struck_at = await target.stack.ended_at(service)
        repaired_at = await _repair_killed(target, service, struck_at, OUTAGE_SECONDS)
        return [Fault(f"killed {service}", struck_at, repaired_at)]

    return strike


async def _repair_killed(
    target: Target, service: str, struck_at: datetime, outage_seconds: float = 0
) -> datetime:
    """Wait until a killed service is healthy again. Returns when its repair began."""
    if target.stack.replaces_what_was_killed:
        repaired_at = struck_at
    else:
        await asyncio.sleep(outage_seconds)
        repaired_at = target.now()
        await target.stack.repair(service)
    await target.stack.wait_until_healthy(service)
    return repaired_at


async def _freeze_simulator(target: Target, _: int) -> list[Fault]:
    """Leave submits of a dead gateway waiting in front of the Simulator (ADR 0011).

    They reach it together with the new gateway's lookups of the same Orders.
    """
    await target.stack.pause("simulator")
    await asyncio.sleep(_FREEZE_SECONDS)
    async with target.bots.mid_order():
        await target.stack.kill("gateway")
    struck_at = await target.stack.ended_at("gateway")
    repaired_at = await _repair_killed(target, "gateway", struck_at)
    await target.stack.repair("simulator")
    await target.stack.wait_until_healthy("simulator")
    return [Fault("froze simulator and killed gateway", struck_at, repaired_at)]


async def _restart_redpanda(target: Target, _: int) -> list[Fault]:
    async with target.bots.mid_order():
        await target.stack.restart("redpanda")
    struck_at = await target.stack.ended_at("redpanda")
    repaired_at = target.now()
    await target.stack.wait_until_healthy("redpanda")
    return [Fault("restarted redpanda", struck_at, repaired_at)]


async def _drop_network(target: Target, round_number: int) -> list[Fault]:
    """Cut each connection in turn. Rounds lose the answers and the requests by turns."""
    direction: Direction = "upstream" if round_number % 2 else "downstream"
    faults = []
    for proxy in await target.network.proxies():
        async with target.bots.mid_order():
            await target.network.lose(proxy, direction)
        struck_at = target.now()
        await asyncio.sleep(_CUT_SECONDS)
        repaired_at = target.now()
        await target.network.repair_all()
        faults.append(Fault(f"lost what travels {direction} at {proxy}", struck_at, repaired_at))
        await asyncio.sleep(_PAUSE_BETWEEN_CUTS_SECONDS)
    return faults


async def _delay_network(target: Target, _: int) -> list[Fault]:
    async with target.bots.mid_order():
        for proxy in await target.network.proxies():
            await target.network.delay(proxy)
    struck_at = target.now()
    await asyncio.sleep(_DELAY_SECONDS)
    repaired_at = target.now()
    await target.network.repair_all()
    return [Fault("delayed every connection", struck_at, repaired_at)]


SCENARIOS: Mapping[str, Scenario] = {
    "kill-gateway": Scenario("kill -9 the gateway mid-order", _kill("gateway")),
    "kill-ledger": Scenario("kill -9 the Ledger mid-order", _kill("ledger")),
    "kill-simulator": Scenario("kill -9 the live Simulator mid-order", _kill("simulator")),
    "freeze-simulator": Scenario(
        "freeze the live Simulator, and kill -9 the gateway whose submits wait in front of it",
        _freeze_simulator,
    ),
    "restart-redpanda": Scenario("restart Redpanda mid-order", _restart_redpanda),
    "drop-network": Scenario(
        "lose what travels one way, on one connection after another",
        _drop_network,
        needs_toxiproxy=True,
    ),
    "delay-network": Scenario("delay every connection", _delay_network, needs_toxiproxy=True),
}
