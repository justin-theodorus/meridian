"""What the recorder measures, and the endpoint it serves that on."""

import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest
from fake_binance import SYMBOLS, FakeBinance, depth_update, snapshot, trade
from prometheus_client import REGISTRY
from recorded_tape import until
from telemetry_tools import free_port, sample, scrape

from meridian.recorder import Recording
from meridian.recorder._metrics import RecorderMetrics

NS_PER_MS = 10**6
TRADED_AT = 1_700_000_000_000 * NS_PER_MS
"""When the fake Binance's trades happened."""


def measured(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(f"meridian_recorder_{name}", labels) or 0


def test_messages_gaps_and_reconnects_are_counted(tmp_path: Path) -> None:
    # The counts are the whole run's.
    def counts() -> tuple[float, ...]:
        return (
            measured("messages_total"),
            measured("gaps_total", symbol="BTCUSDT"),
            measured("gaps_total", symbol="ETHUSDT"),
            measured("reconnects_total"),
        )

    before = counts()
    with Recording.open(tmp_path / "tape", SYMBOLS, RecorderMetrics(SYMBOLS)) as recording:
        recording.on_message(depth_update("BTCUSDT", 100, 100).encode(), TRADED_AT)
        recording.on_snapshot("BTCUSDT", snapshot(100).encode(), TRADED_AT)
        recording.on_message(b"unusable", TRADED_AT)
        recording.on_disconnect()
        recording.on_message(depth_update("BTCUSDT", 111, 114).encode(), TRADED_AT)

    assert [now - then for now, then in zip(counts(), before, strict=True)] == [3, 1, 0, 1]


@pytest.mark.parametrize(("lag_ms", "bucket"), [(60, "0.075"), (-60, "0.005")])
def test_lag_is_measured_from_the_exchanges_timestamp(
    tmp_path: Path, lag_ms: int, bucket: str
) -> None:
    def below(limit: str) -> float:
        return measured("lag_seconds_bucket", symbol="ETHUSDT", le=limit)

    def total() -> float:
        return measured("lag_seconds_sum", symbol="ETHUSDT")

    before, total_before = below(bucket), total()
    with Recording.open(tmp_path / "tape", SYMBOLS, RecorderMetrics(SYMBOLS)) as recording:
        recording.on_message(trade("ETHUSDT", 1).encode(), TRADED_AT + lag_ms * NS_PER_MS)

    assert below(bucket) == before + 1
    # Clocks that disagree must not make the sum fall, which Prometheus takes for a restart.
    assert total() - total_before == pytest.approx(max(lag_ms, 0) / 1000)


def test_recorder_serves_its_metrics(tmp_path: Path) -> None:
    venue = FakeBinance()
    port = free_port()

    def metric(name: str) -> float:
        try:
            return sample(scrape(port), f"meridian_recorder_{name} ")
        except httpx.ConnectError:
            return 0

    async def wait_for(name: str) -> None:
        async with asyncio.timeout(20):
            while await asyncio.to_thread(metric, name) == 0:
                await asyncio.sleep(0.05)

    async def scenario() -> int | None:
        async with venue.running():
            process = await asyncio.create_subprocess_exec(
                *(sys.executable, "-m", "meridian.recorder"),
                env={
                    **os.environ,
                    "MERIDIAN_TAPE_DIR": str(tmp_path / "tape"),
                    "MERIDIAN_STREAM_URL": f"ws://127.0.0.1:{venue.port}",
                    "MERIDIAN_REST_URL": f"http://127.0.0.1:{venue.port}",
                    "MERIDIAN_METRICS_PORT": str(port),
                },
            )
            try:
                await until(lambda: len(venue.snapshots_served) == len(SYMBOLS))
                await wait_for("messages_total")
                await wait_for('lag_seconds_count{symbol="BTCUSDT"}')
                assert await asyncio.to_thread(metric, 'gaps_total{symbol="ETHUSDT"}') == 0
                venue.disconnect()
                await wait_for("reconnects_total")
                await wait_for('gaps_total{symbol="ETHUSDT"}')
            finally:
                process.terminate()
            return await process.wait()

    assert asyncio.run(scenario()) == 0
