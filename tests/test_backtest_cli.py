from pathlib import Path

import polars as pl
import pytest
from market_tape import BTC, ask, bid, snapshot, trade, update, write_market_tape

from meridian.backtest.__main__ import main
from meridian.marketdata import Side

SECOND = 10**9


@pytest.fixture
def tape(tmp_path: Path) -> Path:
    records = [
        (i * SECOND, trade(Side.SELL, "98", "1") if i % 2 else update(bid("90", str(i))))
        for i in range(1, 60)
    ]
    return write_market_tape(
        tmp_path / "tape", [(0, snapshot(bid("99", "5"), ask("101", "5"))), *records]
    )


def test_it_backtests_the_reference_strategy_and_reports_the_throughput(
    tape: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "results" / "run"

    status = main(
        [str(tape), "--symbol", BTC, "--out", str(out), "--until", "1970-01-01T00:00:50Z"]
    )

    assert status == 0
    (summary,) = pl.read_parquet(out / "summary.parquet").rows(named=True)
    assert summary["fills"] > 0
    assert summary["tape_records"] == 50
    report = capsys.readouterr().out
    assert "market records/s (50 in" in report
    assert summary["output_hash"] in report


def test_it_passes_params_to_the_named_strategy(tape: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    arguments = [str(tape), "--symbol", BTC, "--out", str(out), "--from", "2"]

    status = main(
        [
            *arguments,
            "--strategy",
            "meridian.backtest.reference:JoinBestPrices",
            "--params",
            '{"order_quantity": 5}',
        ]
    )

    assert status == 0
    (summary,) = pl.read_parquet(out / "summary.parquet").rows(named=True)
    assert '"order_quantity": 5' in summary["params"]
    assert summary["tape_records"] == 58


def test_it_runs_under_the_chosen_queue_model(
    tape: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = [str(tape), "--symbol", BTC, "--queue-model", "pessimistic"]

    assert main([*arguments, "--out", str(tmp_path / "run")]) == 0

    (summary,) = pl.read_parquet(tmp_path / "run" / "summary.parquet").rows(named=True)
    assert summary["queue_model"] == "pessimistic"
    assert "Queue model    pessimistic" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--strategy", "no_such_module:Strategy"], "no_such_module"),
        (["--strategy", "pathlib:Path"], "is not a Strategy"),
        (["--params", '{"unknown": 1}'], "unknown"),
        (["--params", '{"order_quantity": 0}'], "must be positive"),
        (["--from", "60"], "No market records"),
    ],
)
def test_it_reports_a_mistake_without_writing_results(
    tape: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    out = tmp_path / "run"

    status = main([str(tape), "--symbol", BTC, "--out", str(out), *extra])

    assert status == 1
    assert message in capsys.readouterr().err
    assert not out.exists()


def test_it_keeps_earlier_results(
    tape: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([str(tape), "--symbol", BTC, "--out", str(tmp_path)]) == 1
    assert "already exists" in capsys.readouterr().err
