"""The live Simulator killed at random moments. CI kills it a few times; to run longer:

MERIDIAN_CRASH_KILLS=200 uv run pytest tests/test_simulator_crashes.py

MERIDIAN_CRASH_SEED repeats a run's orders and market, though not the exact moments of its kills.
"""

import asyncio
import os
import random
from pathlib import Path

import pytest
from crash_loop import CrashLoop

KILLS = int(os.environ.get("MERIDIAN_CRASH_KILLS", "8"))
SEED = int(os.environ.get("MERIDIAN_CRASH_SEED", random.randrange(2**32)))


def test_every_kill_rebuilds_the_same_book_and_repeats_the_same_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    print(f"MERIDIAN_CRASH_SEED={SEED}")

    report = asyncio.run(CrashLoop.run(tmp_path, kills=KILLS, seed=SEED))

    with capsys.disabled():
        print(f"\n{report}")
    assert len(report.recoveries) == KILLS + 1
    assert report.updates_repeated > 0
    assert report.fills > 0
