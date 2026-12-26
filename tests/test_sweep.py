"""Parameter sweeps, through `run_sweep` and `python -m meridian.backtest --sweep`."""

import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from market_tape import BTC, ask, bid, snapshot, trade, update, write_market_tape
from sweep_strategies import BuysOncePerProcess

from meridian.backtest import (
    InvalidSweepError,
    JoinBestPrices,
    run_backtest,
    run_sweep,
)
from meridian.backtest.__main__ import main
from meridian.engine import FeeRates, QueueModel
from meridian.marketdata import Side

SECOND = 10**9
REFERENCE = "meridian.backtest:JoinBestPrices"
RESULT_FILES = ["pnl_curve.parquet", "summary.parquet", "trades.parquet"]


@pytest.fixture
def tape(tmp_path: Path) -> Path:
    # The best ask moves between 100 and 101.
    records = [
        (i * SECOND, trade(Side.SELL, "98", "1") if i % 2 else update(ask("100", str(i % 4))))
        for i in range(1, 60)
    ]
    return write_market_tape(
        tmp_path / "tape", [(0, snapshot(bid("99", "5"), ask("101", "5"))), *records]
    )


def assert_same_files(run: Path, single: Path) -> None:
    assert sorted(path.name for path in run.iterdir()) == RESULT_FILES
    for name in RESULT_FILES:
        assert (run / name).read_bytes() == (single / name).read_bytes()


def test_every_run_matches_a_single_run_with_the_same_parameters(
    tape: Path, tmp_path: Path
) -> None:
    fees = FeeRates(maker=75_000, taker=100_000)
    table = run_sweep(
        REFERENCE,
        {"order_quantity": [1_000_000, 5_000_000], "timer_interval_ns": [5 * SECOND, 7 * SECOND]},
        tape,
        [BTC],
        tmp_path / "sweep",
        params={"max_exposure": 20_000_000},
        processes=2,
        start=2,
        until=58,
        queue_model=QueueModel.PESSIMISTIC,
        fee_rates=fees,
        latency_ns=SECOND // 2,
        sample_interval_ns=10 * SECOND,
    )

    assert table["run"].to_list() == ["1", "2", "3", "4"]
    expected = [
        (quantity, timer)
        for quantity in (1_000_000, 5_000_000)
        for timer in (5 * SECOND, 7 * SECOND)
    ]
    for row, (quantity, timer) in zip(table.iter_rows(named=True), expected, strict=True):
        single = run_backtest(
            JoinBestPrices(
                order_quantity=quantity, max_exposure=20_000_000, timer_interval_ns=timer
            ),
            tape,
            [BTC],
            start=2,
            until=58,
            queue_model=QueueModel.PESSIMISTIC,
            fee_rates=fees,
            latency_ns=SECOND // 2,
            sample_interval_ns=10 * SECOND,
        )
        single.write(tmp_path / "single" / row["run"])
        assert single.summary.fills > 0
        assert row["output_hash"] == single.summary.output_hash
        assert_same_files(tmp_path / "sweep" / row["run"], tmp_path / "single" / row["run"])
    assert table["output_hash"].n_unique() == 4


def test_the_summary_table_holds_every_runs_summary(tape: Path, tmp_path: Path) -> None:
    out = tmp_path / "sweep"

    table = run_sweep(
        REFERENCE, {"order_quantity": [1_000_000, 2_000_000]}, tape, [BTC], out, processes=2
    )

    assert sorted(path.name for path in out.iterdir()) == ["1", "2", "sweep.parquet"]
    assert pl.read_parquet(out / "sweep.parquet").equals(table)
    summaries = pl.concat([pl.read_parquet(out / run / "summary.parquet") for run in "12"])
    assert table.drop("run", "swept").equals(summaries)
    assert [json.loads(swept) for swept in table["swept"]] == [
        {"order_quantity": 1_000_000},
        {"order_quantity": 2_000_000},
    ]


def test_runs_are_in_progress_at_the_same_time_in_separate_processes(
    tape: Path, tmp_path: Path
) -> None:
    meeting = tmp_path / "meeting"
    meeting.mkdir()

    run_sweep(
        "sweep_strategies:MeetsOtherRuns",
        {"name": ["first", "second"]},
        tape,
        [BTC],
        tmp_path / "sweep",
        params={"directory": str(meeting), "runs": 2},
        processes=2,
    )

    process_ids = {int(path.read_text()) for path in meeting.iterdir()}
    assert len(process_ids) == 2
    assert os.getpid() not in process_ids


def test_a_run_does_not_see_what_an_earlier_run_left_in_its_process(
    tape: Path, tmp_path: Path
) -> None:
    table = run_sweep(
        "sweep_strategies:BuysOncePerProcess",
        {"price": [101, 102, 103]},
        tape,
        [BTC],
        tmp_path / "sweep",
        processes=1,
    )

    single = run_backtest(BuysOncePerProcess(price=103), tape, [BTC])
    assert table["orders"].to_list() == [1, 1, 1]
    assert table["output_hash"][2] == single.summary.output_hash


@pytest.mark.parametrize(
    ("grid", "params", "message"),
    [
        ({}, {}, "at least one parameter"),
        ({"order_quantity": []}, {}, "order_quantity needs a list of values"),
        ({"order_quantity": 5}, {}, "order_quantity needs a list of values"),
        ({"order_quantity": "12"}, {}, "order_quantity needs a list of values"),
        ({"order_quantity": [1]}, {"order_quantity": 2}, "order_quantity is both"),
        ({"order_quantity": [1, 0]}, {}, "must be positive"),
        ({"timer_interval_ns": [SECOND, 0]}, {}, "timer_interval_ns must be positive"),
        ({"unknown": [1]}, {}, "unknown"),
        ({"order_quantity": [Decimal(1)]}, {}, "not JSON serializable"),
    ],
)
def test_a_grid_it_cannot_run_is_refused_before_any_run(
    tape: Path, tmp_path: Path, grid: dict[str, Any], params: dict[str, int], message: str
) -> None:
    with pytest.raises(InvalidSweepError, match=message):
        run_sweep(REFERENCE, grid, tape, [BTC], tmp_path / "sweep", params=params, processes=1)

    assert not (tmp_path / "sweep").exists()


def test_earlier_results_are_kept(tape: Path, tmp_path: Path) -> None:
    with pytest.raises(FileExistsError):
        run_sweep(REFERENCE, {"order_quantity": [1]}, tape, [BTC], tmp_path, processes=1)


def test_the_command_prints_the_runs_side_by_side(
    tape: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "sweep"
    grid = '{"order_quantity": [1000000, 2000000]}'
    options = ["--params", '{"max_exposure": 4000000}', "--maker-fee", "0.001", "--processes", "2"]

    status = main([str(tape), "--symbol", BTC, "--out", str(out), "--sweep", grid, *options])

    assert status == 0
    table = pl.read_parquet(out / "sweep.parquet")
    assert table["maker_fee_rate"].unique().to_list() == [Decimal("0.001")]
    assert all('"max_exposure": 4000000' in params for params in table["params"])
    lines = capsys.readouterr().out.splitlines()
    for quantity, row in zip((1_000_000, 2_000_000), table.iter_rows(named=True), strict=True):
        (line,) = [line for line in lines if f"order_quantity={quantity} " in line]
        assert row["output_hash"] in line
        assert str(row["pnl"]) in line


def test_the_command_passes_every_option_to_the_runs(tape: Path, tmp_path: Path) -> None:
    options = ["--from", "2", "--until", "50", "--queue-model", "pessimistic"]
    options += ["--maker-fee", "0.001", "--taker-fee", "0.002", "--latency-ms", "500"]
    command = [str(tape), "--symbol", BTC, *options]

    sweep = ["--sweep", '{"order_quantity": [5000000]}', "--processes", "1"]
    assert main([*command, "--out", str(tmp_path / "sweep"), *sweep]) == 0
    params = ["--params", '{"order_quantity": 5000000}']
    assert main([*command, "--out", str(tmp_path / "single"), *params]) == 0

    assert_same_files(tmp_path / "sweep" / "1", tmp_path / "single")


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--sweep", '{"order_quantity": [0]}'], "must be positive"),
        (["--sweep", '{"order_quantity": [1]}', "--from", "60"], "No market records"),
        (
            ["--sweep", '{"status": [1]}', "--strategy", "sweep_strategies:KillsItsProcess"],
            "terminated abruptly",
        ),
    ],
)
def test_the_command_reports_a_mistake_without_writing_results(
    tape: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    out = tmp_path / "sweep"

    status = main([str(tape), "--symbol", BTC, "--out", str(out), "--processes", "1", *extra])

    assert status == 1
    assert message in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--sweep", "[1]"], "not a JSON object"),
        (["--sweep", "{"], "not a JSON object"),
        (["--sweep", '{"order_quantity": [1]}', "--processes", "0"], "at least 1"),
        (["--processes", "2"], "--processes needs --sweep"),
    ],
)
def test_the_command_refuses_options_it_cannot_use(
    tape: Path,
    tmp_path: Path,
    options: list[str],
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main([str(tape), "--symbol", BTC, "--out", str(tmp_path / "sweep"), *options])

    assert message in capsys.readouterr().err
