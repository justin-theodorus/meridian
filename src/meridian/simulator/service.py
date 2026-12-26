"""The live Simulator's sockets: Binance's feed in, the Venue interface out."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self

import uvicorn

from meridian.engine import QueueModel
from meridian.recorder import RecorderConfig, follow_feed
from meridian.simulator.api import create_app
from meridian.simulator.core import DEFAULT_SEGMENT_BYTES, Simulator
from meridian.simulator.feed import SimulatorFeed
from meridian.simulator.ticks import publish_ticks

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8100
# A gateway waiting for updates is cut off, well inside the 10 seconds Docker allows.
_SHUTDOWN_SECONDS = 1


@dataclass(frozen=True, slots=True)
class SimulatorConfig:
    feed: RecorderConfig
    """Where the market data comes from and which Tape it goes to: the Simulator's own."""
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    segment_bytes: int = DEFAULT_SEGMENT_BYTES
    """Smaller Tape segments make shorter pauses when one is closed, but more files."""
    queue_model: QueueModel | None = None
    """None takes the Tape's, which is proportional for a new one."""
    kafka_bootstrap_servers: str | None = None
    """The bus to publish ticks to. Without it there are none, and orders match all the same."""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        """Read the recorder's variables, plus MERIDIAN_SIMULATOR_HOST, _PORT, _SEGMENT_BYTES and
        _QUEUE_MODEL, and MERIDIAN_KAFKA_BOOTSTRAP_SERVERS.
        """
        port = env.get("MERIDIAN_SIMULATOR_PORT", str(DEFAULT_PORT))
        if not port.isdecimal() or not 0 < int(port) < 2**16:
            raise ValueError(f"MERIDIAN_SIMULATOR_PORT must be a port number, got {port!r}")
        segment_bytes = env.get("MERIDIAN_SIMULATOR_SEGMENT_BYTES", str(DEFAULT_SEGMENT_BYTES))
        if not segment_bytes.isdecimal() or int(segment_bytes) < 1:
            raise ValueError(
                "MERIDIAN_SIMULATOR_SEGMENT_BYTES must be a positive number of bytes, "
                f"got {segment_bytes!r}"
            )
        return cls(
            feed=RecorderConfig.from_env(env),
            host=env.get("MERIDIAN_SIMULATOR_HOST", DEFAULT_HOST),
            port=int(port),
            segment_bytes=int(segment_bytes),
            queue_model=_queue_model(env.get("MERIDIAN_SIMULATOR_QUEUE_MODEL")),
            kafka_bootstrap_servers=env.get("MERIDIAN_KAFKA_BOOTSTRAP_SERVERS") or None,
        )


def _queue_model(name: str | None) -> QueueModel | None:
    if name is None:
        return None
    models = {model.name.lower(): model for model in QueueModel}
    if name not in models:
        raise ValueError(
            f"MERIDIAN_SIMULATOR_QUEUE_MODEL must be one of {', '.join(models)}, got {name!r}"
        )
    return models[name]


async def serve(config: SimulatorConfig, stop: asyncio.Event) -> None:
    """Run until `stop` is set, or until the Tape or the engine fails."""
    with Simulator.open(
        config.feed.tape_directory,
        config.feed.symbols,
        segment_bytes=config.segment_bytes,
        queue_model=config.queue_model,
    ) as simulator:
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(simulator),
                host=config.host,
                port=config.port,
                log_config=None,
                access_log=False,
                timeout_graceful_shutdown=_SHUTDOWN_SECONDS,
            )
        )

        async def stop_server() -> None:
            await stop.wait()
            server.should_exit = True

        feed = SimulatorFeed(simulator, config.feed.symbols)
        background_work = [follow_feed(config.feed, feed), simulator.failed(), stop_server()]
        if config.kafka_bootstrap_servers is not None:
            background_work.append(
                publish_ticks(simulator, config.feed.symbols, config.kafka_bootstrap_servers)
            )
        async with asyncio.TaskGroup() as tasks:
            background = [tasks.create_task(work) for work in background_work]
            await server.serve()
            for task in background:
                task.cancel()
