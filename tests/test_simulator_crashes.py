"""The live Simulator killed at random moments. CI kills it a few times; to run longer:

MERIDIAN_CRASH_KILLS=100 uv run pytest tests/test_simulator_crashes.py

A failed run leaves its Tape in pytest's temporary directory.
"""

import asyncio
import os
from pathlib import Path

import pytest
from crash_loop import CrashLoop

from meridian.engine import QueueModel

KILLS = int(os.environ.get("MERIDIAN_CRASH_KILLS", "8"))


@pytest.mark.parametrize("queue_model", list(QueueModel))
def test_every_kill_rebuilds_the_same_book_and_repeats_the_same_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], queue_model: QueueModel
) -> None:
    report = asyncio.run(CrashLoop.run(tmp_path, kills=KILLS, queue_model=queue_model))

    with capsys.disabled():
        print(f"\n{report}")
    assert len(report.recoveries) == KILLS + 1
    assert report.updates_repeated > 0
    assert report.fills > 0
