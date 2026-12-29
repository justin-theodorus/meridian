"""The chaos command: what it refuses, what it breaks and what it reports."""

import asyncio
import json
import os
import signal
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from meridian.chaos import __main__ as command
from meridian.chaos import _stack
from meridian.chaos.__main__ import main
from meridian.chaos._bots import parse_accounts
from meridian.chaos._results import REPORT_FILE, FaultResult, RunResult, save_result
from meridian.chaos._stack import Stack, StackError

ROOT = Path(__file__).parent.parent
START = datetime(2027, 1, 1, 12, tzinfo=UTC)
ALICE = UUID(int=1)
KEY = "secret-key"
RUN = ("--project", "some-stack", "--target", "test", "kill-gateway")


def result(target: str = "laptop", minute: int = 0, *, duplicates: int = 0) -> RunResult:
    fault = FaultResult(
        what="killed gateway", struck_at=START, orders_under_way=2, recovery_seconds=1.5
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
        faults=[fault, fault.model_copy(update={"recovery_seconds": None})],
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


def test_a_project_that_does_not_run_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    commands: list[str] = []

    async def docker(*arguments: str, **_: object) -> str:
        commands.append(arguments[0])
        return ""

    monkeypatch.setattr(_stack, "_docker", docker)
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

    monkeypatch.setattr(_stack, "_docker", docker)

    async def break_and_repair() -> None:
        stack = Stack({"gateway": "id-gateway", "simulator": "id-simulator"})
        await stack.kill("gateway")
        await stack.pause("simulator")
        await stack.repair_all()

    with pytest.raises(StackError, match="gateway: no space left"):
        asyncio.run(break_and_repair())
    assert ("unpause", "id-simulator") in commands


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
    assert "1.5 s, 1.5 s" in server


def test_no_proxy_is_between_the_gateway_and_the_simulator() -> None:
    """ADR 0021: Toxiproxy can deliver a dead gateway's submit to a restarted Simulator."""
    for path in (ROOT / "deploy/chaos").glob("toxiproxy*.json"):
        assert not [each for each in json.loads(path.read_text()) if "sim" in each["upstream"]]
    for path in (ROOT / "deploy").glob("chaos*.yaml"):
        assert "MERIDIAN_SIMULATOR_URL" not in path.read_text()
