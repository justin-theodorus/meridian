"""The recorder's Docker image against a fake Binance. Runs only when given an image to test:

docker build -f docker/recorder.Dockerfile -t meridian-recorder .
MERIDIAN_RECORDER_IMAGE=meridian-recorder uv run pytest tests/test_recorder_image.py
"""

import asyncio
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from fake_binance import SYMBOLS, FakeBinance
from recorded_tape import assert_book_is_continuous, count, records, until

from meridian.marketdata import BookUpdate, Gap, Trade

IMAGE = os.environ.get("MERIDIAN_RECORDER_IMAGE")


def docker(*arguments: str) -> str:
    result = subprocess.run(["docker", *arguments], check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.mark.skipif(IMAGE is None, reason="MERIDIAN_RECORDER_IMAGE names no image to test")
def test_image_records_both_symbols_and_continues_the_tape_after_a_restart(tmp_path: Path) -> None:
    assert IMAGE is not None
    tape = tmp_path / "tape"
    container = f"meridian-recorder-test-{uuid.uuid4().hex[:8]}"
    venue = FakeBinance()

    async def until_updates(minimum: int) -> None:
        await until(lambda: all(count(tape, BookUpdate, s) >= minimum for s in SYMBOLS))

    async def scenario(image: str) -> str:
        async with venue.running(host="0.0.0.0"):
            url = f"host.docker.internal:{venue.port}"
            create = [
                *("create", "--name", container, "--user", f"{os.getuid()}:{os.getgid()}"),
                *("--add-host", "host.docker.internal:host-gateway", "-v", f"{tmp_path}:/data"),
                *("-e", f"MERIDIAN_STREAM_URL=ws://{url}", "-e", f"MERIDIAN_REST_URL=http://{url}"),
                image,
            ]
            await asyncio.to_thread(docker, *create)
            await asyncio.to_thread(docker, "start", container)
            await until_updates(5)
            await asyncio.to_thread(docker, "stop", container)
            recorded = max(count(tape, BookUpdate, s) for s in SYMBOLS)
            await asyncio.to_thread(docker, "start", container)
            await until_updates(recorded + 5)
            await asyncio.to_thread(docker, "stop", container)
            return await asyncio.to_thread(
                docker, "inspect", "-f", "{{.State.ExitCode}}", container
            )

    try:
        exit_code = asyncio.run(scenario(IMAGE))
    finally:
        logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
        print(logs.stdout, logs.stderr)
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    assert exit_code == "0"
    for symbol in SYMBOLS:
        assert count(tape, Trade, symbol) > 0
        assert count(tape, Gap, symbol) == 1
        assert_book_is_continuous(records(tape, symbol))
