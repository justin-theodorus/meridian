"""Run the live Simulator until SIGTERM or SIGINT: `python -m meridian.simulator`."""

import asyncio
import logging
import os
import signal

from meridian.simulator.service import SimulatorConfig, serve
from meridian.telemetry import telemetry


async def _run(config: SimulatorConfig) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    # uvicorn raises the signal again once it has shut down, which must not kill the process before
    # the Tape is closed.
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signal_number, stop.set)
    await serve(config, stop)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Two lines for every snapshot and every poll otherwise.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with telemetry("simulator"):
        asyncio.run(_run(SimulatorConfig.from_env(os.environ)))


if __name__ == "__main__":
    main()
