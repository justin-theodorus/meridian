"""How the Backtest command deals with a gateway that is slow, away or refuses."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest
from fastapi import FastAPI, Request, Response
from market_tape import BTC, ask, bid, snapshot, trade, write_market_tape
from web_server import serving

from meridian.backtest import registry
from meridian.backtest.__main__ import main
from meridian.backtest.results import PNL_CURVE_FILE, PNL_CURVE_SCHEMA
from meridian.marketdata import Side

SECOND = 10**9


class FakeRegistry:
    def __init__(self) -> None:
        self.answers: list[int] = []
        """The next statuses to answer with, before 201 again."""
        self.bodies: list[bytes] = []
        self.app = FastAPI()
        self.app.add_api_route("/v1/backtests", self._register, methods=["POST"])

    async def _register(self, request: Request) -> Response:
        self.bodies.append(await request.body())
        status = self.answers.pop(0) if self.answers else 201
        return Response(status_code=status, headers={"Retry-After": "0"})


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    monkeypatch.setattr(registry, "_RETRY_DELAYS_SECONDS", (0.01, 0.01))
    monkeypatch.setenv("MERIDIAN_API_KEY", "mrd_key")
    with serving(fake.app) as url:
        monkeypatch.setenv("MERIDIAN_GATEWAY_URL", url)
        yield fake


@pytest.fixture
def command(tmp_path: Path) -> list[str]:
    records = [(i * SECOND, trade(Side.SELL, "98", "1")) for i in range(1, 60)]
    tape = write_market_tape(
        tmp_path / "tape", [(0, snapshot(bid("99", "5"), ask("101", "5"))), *records]
    )
    return [str(tape), "--symbol", BTC, "--out", str(tmp_path / "run")]


def test_it_sends_the_same_registration_until_it_is_taken(
    gateway: FakeRegistry, command: list[str]
) -> None:
    gateway.answers = [503, 429]

    assert main(command) == 0

    assert len(gateway.bodies) == 3
    assert len(set(gateway.bodies)) == 1


@pytest.mark.parametrize("answers", [[401], [503, 503, 503]])
def test_results_that_are_not_registered_are_kept_and_reported(
    gateway: FakeRegistry,
    command: list[str],
    answers: list[int],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gateway.answers = list(answers)

    assert main(command) == 1

    assert len(gateway.bodies) == len(answers)
    errors = capsys.readouterr().err
    assert f"HTTP {answers[-1]}" in errors
    assert f"python -m meridian.backtest.registry {tmp_path / 'run'}" in errors
    assert "mrd_key" not in errors
    assert registry.main([str(tmp_path / "run")]) == 0


def test_a_run_that_is_refused_does_not_keep_the_others_of_a_sweep_out(
    gateway: FakeRegistry, command: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway.answers = [422]
    sweep = ["--sweep", '{"order_quantity": [1000000, 2000000]}', "--processes", "1"]

    assert main([*command, *sweep]) == 1

    assert len(gateway.bodies) == 2
    output = capsys.readouterr()
    assert "registered     1 " in output.out
    assert output.err.endswith(f"meridian.backtest.registry {tmp_path / 'run' / '1'}\n")


def test_the_finished_runs_of_a_sweep_are_registered_when_a_strategy_fails(
    gateway: FakeRegistry, command: list[str]
) -> None:
    strategy = ["--strategy", "sweep_strategies:DividesByItsParameter"]
    sweep = ["--sweep", '{"divisor": [1, 0]}', "--processes", "1"]

    with pytest.raises(ZeroDivisionError):
        main([*command, *strategy, *sweep])

    [body] = gateway.bodies
    assert json.loads(body)["params"] == {"divisor": 1}


PLAIN_STRATEGY = "sweep_strategies:PlainStrategy"


def test_the_params_of_a_strategy_that_is_no_dataclass_are_registered(
    gateway: FakeRegistry, command: list[str]
) -> None:
    assert main([*command, "--strategy", PLAIN_STRATEGY, "--params", '{"size": 3}']) == 0

    assert json.loads(gateway.bodies[0])["params"] == {"size": 3}


def test_params_that_json_cannot_hold_are_reported(
    gateway: FakeRegistry, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*command, "--strategy", PLAIN_STRATEGY, "--params", '{"size": NaN}']) == 1

    assert gateway.bodies == []
    assert "JSON cannot hold" in capsys.readouterr().err


def test_a_gateway_that_is_away_is_reported(
    command: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(registry, "_RETRY_DELAYS_SECONDS", ())
    monkeypatch.setenv("MERIDIAN_API_KEY", "mrd_key")
    monkeypatch.setenv("MERIDIAN_GATEWAY_URL", "http://127.0.0.1:1")

    assert main(command) == 1
    assert "ConnectError" in capsys.readouterr().err


def test_without_a_gateway_the_run_succeeds_and_says_it_is_not_registered(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(command) == 0
    assert "Not registered" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("", "MERIDIAN_GATEWAY_URL is not set"),
        ("gateway", "http or https"),
        ("http://gateway:80a0", "http or https"),
    ],
)
def test_incomplete_settings_are_reported_before_the_replay(
    command: list[str],
    url: str,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MERIDIAN_API_KEY", "mrd_key")
    monkeypatch.setenv("MERIDIAN_GATEWAY_URL", url)

    assert main(command) == 1

    assert message in capsys.readouterr().err
    assert not (tmp_path / "run").exists()


def test_a_directory_without_results_is_reported(
    gateway: FakeRegistry, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert registry.main([str(tmp_path)]) == 1
    assert "no readable results" in capsys.readouterr().err
    assert gateway.bodies == []


def test_a_long_curve_keeps_its_ends_its_extremes_and_its_deepest_drawdown(
    gateway: FakeRegistry, command: list[str], tmp_path: Path
) -> None:
    assert main(command) == 0
    begin = datetime(2024, 1, 1, tzinfo=UTC)
    # The deepest drawdown, from 900 to 100, is neither the lowest nor the highest of its stretch.
    values = [index % 7 + (800 if index > 20_000 else 0) for index in range(50_000)]
    values[20_000:20_004] = [-5, 900, 100, 800]
    pl.DataFrame(
        [(begin + timedelta(minutes=i), Decimal(value)) for i, value in enumerate(values)],
        schema=PNL_CURVE_SCHEMA,
        orient="row",
    ).write_parquet(tmp_path / "run" / PNL_CURVE_FILE)

    assert registry.main([str(tmp_path / "run")]) == 0

    curve = json.loads(gateway.bodies[-1])["pnl_curve"]
    assert len(curve) <= registry.MAX_CURVE_POINTS
    times = [point["timestamp"] for point in curve]
    assert times == sorted(times)
    assert times[0] == begin.isoformat()
    assert times[-1] == (begin + timedelta(minutes=49_999)).isoformat()
    pnl = [Decimal(point["pnl"]) for point in curve]
    assert (min(pnl), max(pnl)) == (Decimal(-5), Decimal(900))
    assert max(Decimal(point["drawdown"]) for point in curve) == 800
