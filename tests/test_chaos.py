"""The chaos command: what it refuses, what it breaks and what it reports."""

import asyncio
import json
import os
import re
import signal
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from meridian.chaos import __main__ as command
from meridian.chaos import _compose, _pods, _run
from meridian.chaos.__main__ import main
from meridian.chaos._bots import Bots, Pace, parse_accounts
from meridian.chaos._compose import ComposeStack
from meridian.chaos._pods import PodStack
from meridian.chaos._records import (
    BookedFill,
    FillRecord,
    GatewayRecords,
    LedgerRecords,
    OrderRecord,
)
from meridian.chaos._results import REPORT_FILE, FaultResult, RunResult, render_report, save_result
from meridian.chaos._scenarios import Fault, Target
from meridian.chaos._stack import StackError

ROOT = Path(__file__).parent.parent
START = datetime(2027, 1, 1, 12, tzinfo=UTC)
ALICE = UUID(int=1)
KEY = "secret-key"
RUN = ("--project", "some-stack", "--target", "test", "kill-gateway")
ON_KIND = ("--kind", "some-cluster", "--target", "test")


def result(target: str = "laptop", minute: int = 0, *, duplicates: int = 0) -> RunResult:
    fault = FaultResult(
        what="killed gateway",
        struck_at=START,
        orders_under_way=2,
        recovery_seconds_by_venue={"simulator": 1.5, "binance_testnet": 0.2},
    )
    return RunResult(
        scenario="kill-gateway",
        target=target,
        machine="a machine",
        started_at=START + timedelta(minutes=minute),
        ended_at=START + timedelta(minutes=minute + 1),
        venues=["simulator"],
        bots=2,
        submits=101,
        orders=100,
        orders_by_status={"FILLED": 100},
        fills=90,
        faults=[fault, fault.model_copy(update={"recovery_seconds_by_venue": {"simulator": 0.5}})],
        duplicate_fills=["twice"] * duplicates,
        differences=[],
        problems=[],
    )


def test_accounts_are_read_as_pairs_of_id_and_key() -> None:
    [account] = parse_accounts(f" {ALICE}:{KEY}\n")

    assert (account.id, account.api_key) == (ALICE, KEY)
    assert KEY not in repr(account)


@pytest.mark.parametrize(
    "text",
    ["", str(ALICE), f"{ALICE}:", f"alice:{KEY}", f"{ALICE}:{KEY} {ALICE}:{KEY}"],
)
def test_accounts_that_cannot_be_used_are_refused_without_showing_a_key(text: str) -> None:
    with pytest.raises(ValueError, match="Account") as refused:
        parse_accounts(text)

    assert KEY not in str(refused.value)


@pytest.mark.parametrize("missing", ["--project", "--target"])
def test_the_stack_to_break_is_never_guessed(missing: str) -> None:
    position = RUN.index(missing)

    with pytest.raises(SystemExit):
        main([*RUN[:position], *RUN[position + 2 :]])


def test_a_run_breaks_either_a_compose_project_or_a_kind_cluster() -> None:
    with pytest.raises(SystemExit):
        main([*RUN, "--kind", "some-cluster"])


def test_all_scenarios_on_kind_are_those_that_need_no_toxiproxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran: list[str] = []

    async def scenario(name: str, _: object) -> RunResult:
        ran.append(name)
        return result()

    monkeypatch.setattr(command, "run_scenario", scenario)
    monkeypatch.setenv("MERIDIAN_CHAOS_ACCOUNTS", f"{ALICE}:{KEY}")

    assert main([*ON_KIND, "all", "--out", str(tmp_path)]) == 0
    assert ran == [
        *("kill-gateway", "kill-ledger", "kill-simulator", "freeze-simulator"),
        "restart-redpanda",
    ]


def test_a_scenario_that_needs_toxiproxy_is_refused_on_kind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MERIDIAN_CHAOS_ACCOUNTS", f"{ALICE}:{KEY}")

    assert main([*ON_KIND, "drop-network"]) == 1
    assert "drop-network needs Toxiproxy" in capsys.readouterr().err


def test_a_project_that_does_not_run_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    commands: list[str] = []

    async def docker(*arguments: str, **_: object) -> str:
        commands.append(arguments[0])
        return ""

    monkeypatch.setattr(_compose, "docker", docker)
    monkeypatch.setenv("MERIDIAN_CHAOS_ACCOUNTS", f"{ALICE}:{KEY}")

    assert main([*RUN, "--out", str(tmp_path)]) == 1
    assert "some-stack has 0 running containers" in capsys.readouterr().err
    assert set(commands) == {"ps"}


def test_a_service_that_cannot_be_repaired_does_not_keep_the_others_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []

    async def docker(*arguments: str, **_: object) -> str:
        commands.append(arguments)
        if arguments == ("start", "id-gateway"):
            raise StackError("no space left")
        is_paused = arguments[-1] == "id-simulator"
        return json.dumps({"Paused": is_paused, "Running": is_paused})

    monkeypatch.setattr(_compose, "docker", docker)

    async def break_and_repair() -> None:
        stack = ComposeStack({"gateway": "id-gateway", "simulator": "id-simulator"})
        await stack.kill("gateway")
        await stack.pause("simulator")
        await stack.repair_all()

    with pytest.raises(StackError, match="gateway: no space left"):
        asyncio.run(break_and_repair())
    assert ("unpause", "id-simulator") in commands


class FakeNode:
    """A kind node with one pod per service, which answers the commands of `PodStack`."""

    def __init__(self, *services: str, nodes: int = 1) -> None:
        self.pods = [self.pod(service) for service in services]
        self.nodes = nodes
        self.commands: list[tuple[str, ...]] = []

    @staticmethod
    def pod(service: str, *, ready: str = "True", **metadata: str) -> dict[str, Any]:
        return {
            "metadata": {"name": f"{service}-0", **metadata},
            "service": service,
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": ready}],
                "containerStatuses": [{"containerID": f"containerd://id-{service}"}],
            },
        }

    async def docker(self, *arguments: str, **options: object) -> str:
        self.commands.append(arguments)
        if arguments[0] == "ps":
            return "node\n" * self.nodes
        assert arguments[:3] == ("exec", "--interactive", "node")
        if "pods" in arguments:
            service = arguments[arguments.index("--selector") + 1].partition("=")[2]
            return json.dumps({"items": [pod for pod in self.pods if pod["service"] == service]})
        return "2027-01-01T12:00:00.250000Z\n" if "bash" in arguments else ""


@pytest.mark.parametrize("nodes", [0, 2])
def test_a_kind_cluster_without_exactly_one_node_is_left_alone(
    nodes: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = FakeNode("gateway", nodes=nodes)
    monkeypatch.setattr(_pods, "docker", node.docker)

    with pytest.raises(StackError, match=f"some-cluster has {nodes} running nodes"):
        asyncio.run(PodStack.find("some-cluster", ["gateway"]))
    assert {command[0] for command in node.commands} == {"ps"}


def test_a_kind_cluster_whose_services_are_not_ready_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = FakeNode()
    node.pods = [node.pod("gateway", ready="False")]
    monkeypatch.setattr(_pods, "docker", node.docker)

    with pytest.raises(StackError, match="gateway is Running and not ready"):
        asyncio.run(PodStack.find("some-cluster", ["gateway"]))


def test_a_killed_pod_is_never_deleted_by_force_and_tells_when_it_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = FakeNode("gateway")
    monkeypatch.setattr(_pods, "docker", node.docker)

    async def kill() -> datetime:
        stack = PodStack("node", ["gateway"])
        await stack.kill("gateway")
        return await stack.ended_at("gateway")

    assert asyncio.run(kill()) == START + timedelta(milliseconds=250)
    [killing] = [command for command in node.commands if "bash" in command]
    assert killing[-3:] == ("id-gateway", "gateway-0", "kill")
    assert not [word for word in killing if "--force" in word or "--grace-period=0" in word]


def test_a_service_is_healthy_only_once_its_new_pod_is_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = FakeNode()
    ending = node.pod("gateway", deletionTimestamp="2027-01-01T12:00:00Z")
    states = [[ending], [ending, node.pod("gateway", ready="False")], [node.pod("gateway")]]
    seen = 0

    async def docker(*arguments: str, **_: object) -> str:
        nonlocal seen
        node.pods = states[min(seen, 2)]
        seen += 1
        return await node.docker(*arguments)

    monkeypatch.setattr(_pods, "docker", docker)

    asyncio.run(PodStack("node", ["gateway"]).wait_until_healthy("gateway"))
    assert seen == 3


def test_only_a_frozen_pod_needs_a_repair_on_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    node = FakeNode("gateway", "simulator")
    monkeypatch.setattr(_pods, "docker", node.docker)

    async def break_and_repair() -> None:
        stack = PodStack("node", ["gateway", "simulator"])
        await stack.kill("gateway")
        await stack.pause("simulator")
        node.commands.clear()
        await stack.repair_all()

    asyncio.run(break_and_repair())
    [resuming] = [command for command in node.commands if "bash" in command]
    assert "resume" in resuming[5]
    assert resuming[-1] == "id-simulator"


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_repeated_signal_does_not_interrupt_the_repair(
    sent: signal.Signals, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`uv run` passes on a signal that the terminal has sent to both of them."""
    events: list[str] = []

    async def scenario(*_: object) -> RunResult:
        try:
            os.kill(os.getpid(), sent)
            await asyncio.sleep(10)
        finally:
            os.kill(os.getpid(), sent)
            await asyncio.sleep(0.05)
            events.append("repaired")
        return result()

    monkeypatch.setattr(command, "run_scenario", scenario)
    monkeypatch.setenv("MERIDIAN_CHAOS_ACCOUNTS", f"{ALICE}:{KEY}")

    assert main([*RUN, "--out", str(tmp_path)]) == 1
    assert events == ["repaired"]


def test_a_run_passes_only_without_duplicates_differences_and_problems() -> None:
    assert result().is_passed
    for field in ("duplicate_fills", "differences", "problems"):
        assert not result().model_copy(update={field: ["something"]}).is_passed


def test_the_report_adds_up_the_runs_of_each_target_apart(tmp_path: Path) -> None:
    save_result(result(), tmp_path)
    save_result(result(minute=1, duplicates=1), tmp_path)
    path = save_result(result("server", minute=2), tmp_path)

    assert RunResult.model_validate_json(path.read_bytes()) == result("server", minute=2)
    laptop, server = (tmp_path / REPORT_FILE).read_text().split("## server")
    assert "1 duplicate fills and 0 differences" in laptop
    assert "over 200 Orders and 180 fills in 2 runs, 1 of which passed" in laptop
    assert "over 100 Orders and 90 fills in 1 runs, 1 of which passed" in server
    assert "| 1.0 s, 1.5 s |" in server


def test_the_report_names_a_venue_that_did_not_recover() -> None:
    [fault, _] = result().faults
    down = fault.model_copy(
        update={"recovery_seconds_by_venue": {"simulator": None, "binance_testnet": 0.2}}
    )

    some = render_report([result().model_copy(update={"faults": [fault, down]})])
    none = render_report([result().model_copy(update={"faults": [down]})])

    assert "| 1.5 s, 1.5 s; simulator did not recover from 1 of 2 |" in some
    assert "| simulator did not recover from 1 of 1 |" in none


def test_the_report_leaves_out_a_recovery_that_was_not_measured_per_venue(tmp_path: Path) -> None:
    old = json.loads(result().model_dump_json())
    for fault in old["faults"]:
        del fault["recovery_seconds_by_venue"]
        fault["recovery_seconds"] = 0.123
    (tmp_path / "20260101T000000Z-old.json").write_text(json.dumps(old))
    save_result(result(minute=1), tmp_path)

    report = (tmp_path / REPORT_FILE).read_text()
    assert "| left out, not measured per Venue |" in report
    assert "0.1 s" not in report
    assert "| 1.0 s, 1.5 s |" in report


@pytest.mark.parametrize("recovers", [True, False])
def test_a_round_goes_on_until_the_simulator_recovers_though_the_testnet_trades_on(
    recovers: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The testnet's fills come at once. The Simulator's come on the third look, or never."""
    bob, looks = UUID(int=2), 0
    repaired_at = datetime.now(UTC)

    def fills_so_far() -> list[tuple[UUID, str, float]]:
        simulated = [(ALICE, "simulator", 0.05)] if recovers and looks >= 3 else []
        return [(bob, "binance_testnet", 0.001), *simulated]

    async def read_gateway(*_: object) -> GatewayRecords:
        nonlocal looks
        looks += 1
        orders = [
            OrderRecord(
                id=account,
                account_id=account,
                idempotency_key="key",
                status="FILLED",
                quantity=Decimal(1),
                filled_quantity=Decimal(1),
                created_at=repaired_at,
                acknowledged_at=repaired_at,
            )
            for account, _, _ in fills_so_far()
        ]
        fills = [
            FillRecord.model_validate(
                {
                    "account_id": account,
                    "order_id": account,
                    "venue": venue,
                    "venue_fill_id": venue,
                    "quantity": 1,
                    "filled_at": repaired_at,
                }
            )
            for account, venue, _ in fills_so_far()
        ]
        return GatewayRecords(unpublished=0, orders=orders, fills=fills, positions=[])

    async def read_ledger(*_: object) -> LedgerRecords:
        booked = [
            BookedFill(
                account_id=account,
                venue_fill_id=venue,
                booked_at=repaired_at + timedelta(seconds=seconds),
                changes={},
            )
            for account, venue, seconds in fills_so_far()
        ]
        return LedgerRecords(fills=booked, traded=[], positions=[])

    monkeypatch.setattr(_run, "read_gateway", read_gateway)
    monkeypatch.setattr(_run, "read_ledger", read_ledger)
    monkeypatch.setattr(_run, "_RECOVERY_POLL_SECONDS", 0.03)
    monkeypatch.setattr(_run, "RECOVERY_TIMEOUT_SECONDS", 0.3)
    bots = Bots("http://unused", [], Pace("BTCUSDT", 1, bots_per_account=1, orders_per_second=1))
    target = Target(ComposeStack({}), bots, None, timedelta())
    fault = Fault("killed simulator", repaired_at, repaired_at)
    venues = {ALICE: "simulator", bob: "binance_testnet"}

    async def one_round() -> FaultResult:
        await _run._await_recovery(target, [fault], venues)
        ended = _run._Round([fault], target.now())
        records = (await read_gateway(), await read_ledger())
        return _run._fault_results(ended, *records, venues)[0]

    found = asyncio.run(one_round())

    simulated = 0.05 if recovers else None
    assert found.recovery_seconds_by_venue == {"binance_testnet": 0.001, "simulator": simulated}
    assert found.recovery_seconds == simulated
    assert looks == 4 if recovers else looks > 4


def test_no_proxy_is_between_the_gateway_and_the_simulator() -> None:
    """ADR 0021: Toxiproxy can deliver a dead gateway's submit to a restarted Simulator."""
    for path in (ROOT / "deploy/chaos").glob("toxiproxy*.json"):
        assert not [each for each in json.loads(path.read_text()) if "sim" in each["upstream"]]
    for path in (ROOT / "deploy").glob("chaos*.yaml"):
        assert "MERIDIAN_SIMULATOR_URL" not in path.read_text()
    urls = [
        url
        for path in (ROOT / "deploy/kind").rglob("*.yaml")
        for url in re.findall(r"MERIDIAN_SIMULATOR_URL\W+value: (\S+)", path.read_text())
    ]
    assert urls == ["http://simulator:8100"]
