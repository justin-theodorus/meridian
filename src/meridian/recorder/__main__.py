"""Run the recorder until SIGTERM or SIGINT: `python -m meridian.recorder`."""

import asyncio
import contextlib
import logging
import os
import signal

from meridian.recorder._metrics import RecorderMetrics
from meridian.recorder.service import RecorderConfig, record
from meridian.telemetry import telemetry


async def _run(config: RecorderConfig) -> None:
    recording = asyncio.create_task(record(config, RecorderMetrics(config.symbols)))
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signal_number, recording.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await recording


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    with telemetry("recorder"):
        asyncio.run(_run(RecorderConfig.from_env(os.environ)))


if __name__ == "__main__":
    main()
