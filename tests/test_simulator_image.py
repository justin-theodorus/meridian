"""The live Simulator's Docker image on a fake Binance. Runs only when given an image to test:

docker build -f deploy/simulator.Dockerfile -t meridian-simulator .
MERIDIAN_SIMULATOR_IMAGE=meridian-simulator uv run pytest tests/test_simulator_image.py
"""

import asyncio
import os
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest
from fake_binance import FakeBinance
from simulator_session import ALICE, BOB, Session, config_for, fills, limit, until_up

from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import Side

IMAGE = os.environ.get("MERIDIAN_SIMULATOR_IMAGE")


def docker(*arguments: str) -> str:
    result = subprocess.run(["docker", *arguments], check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.mark.skipif(IMAGE is None, reason="MERIDIAN_SIMULATOR_IMAGE names no image to test")
def test_image_matches_orders_and_keeps_them_when_it_is_killed(tmp_path: Path) -> None:
    assert IMAGE is not None
    container = f"meridian-simulator-test-{uuid.uuid4().hex[:8]}"
    binance = FakeBinance(is_ticking=False)

    async def scenario(image: str) -> str:
        async with binance.running(host="0.0.0.0"):
            port = config_for(binance, tmp_path).port
            feed = f"host.docker.internal:{binance.port}"
            create = [
                *("create", "--name", container, "--user", f"{os.getuid()}:{os.getgid()}"),
                *("--add-host", "host.docker.internal:host-gateway", "-v", f"{tmp_path}:/data"),
                *("-e", f"MERIDIAN_STREAM_URL=ws://{feed}"),
                *("-e", f"MERIDIAN_REST_URL=http://{feed}"),
                *("-p", f"127.0.0.1:{port}:8100"),
                image,
            ]
            await asyncio.to_thread(docker, *create)
            await asyncio.to_thread(docker, "start", container)
            url = f"http://127.0.0.1:{port}"
            async with SimulatorVenue(url) as venue, httpx.AsyncClient(base_url=url) as http:
                await until_up(http)
                await Session(binance, venue, http).sync_books()
                sell = limit(ALICE, "sell", Side.SELL, "100.5", "2")
                await venue.submit(sell)
                await venue.submit(limit(BOB, "buy", Side.BUY, "100.5"))
                before = await fills(venue, 2)

                await asyncio.to_thread(docker, "kill", container)
                await asyncio.to_thread(docker, "start", container)
                await until_up(http)
                assert await venue.has_order(sell)
                assert await fills(venue, 2) == before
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
