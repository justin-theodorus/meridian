"""A live Simulator process on a fake Binance, driven from the test's thread."""

import contextlib
import sys
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from pathlib import Path
from subprocess import Popen
from typing import Any

import httpx
from anyio.from_thread import BlockingPortal, start_blocking_portal
from fake_binance import FakeBinance, depth_update
from processes import running
from simulator_session import Session, config_for, submit_until_refused, until_up

from meridian.gateway.simulator_venue import SimulatorVenue
from meridian.gateway.venue import VenueOrder, VenueOrderRef, VenueRejectedError


class LiveSimulator:
    """Keeps its Tape, its port and its market from one `running` to the next."""

    def __init__(
        self, tape: Path, portal: BlockingPortal, binance: FakeBinance, bus: str | None
    ) -> None:
        self._config = config_for(binance, tape, bus)
        self._portal = portal
        self._binance = binance

    @property
    def url(self) -> str:
        return f"http://{self._config.host}:{self._config.port}"

    @contextmanager
    def running(self) -> Iterator[Popen[bytes]]:
        """Run it until the end of the `with`, which kills it. It takes orders from the start."""
        self._binance.streams_requested.clear()
        bus = self._config.kafka_bootstrap_servers
        with running(
            sys.executable,
            "-m",
            "meridian.simulator",
            MERIDIAN_TAPE_DIR=str(self._config.feed.tape_directory),
            MERIDIAN_STREAM_URL=self._config.feed.stream_url,
            MERIDIAN_REST_URL=self._config.feed.rest_url,
            MERIDIAN_SIMULATOR_PORT=str(self._config.port),
            MERIDIAN_KAFKA_BOOTSTRAP_SERVERS=bus or "",
        ) as process:
            self._in_session(_get_ready)
            yield process

    def send_market(self, *messages: str) -> None:
        self._portal.call(self._binance.send, *messages)

    def lose_book(self) -> None:
        """Skip some of BTCUSDT's updates, and wait until the Simulator refuses its orders."""
        self._binance.refuse_snapshots = [(503, {})] * 1000
        self.send_market(depth_update("BTCUSDT", 110, 110))
        self._in_session(_wait_until_refused)

    def submit(self, order: VenueOrder) -> None:
        """Deliver an order the way a gateway other than the test's would."""
        self._in_session(lambda session: session.venue.submit(order))

    def state(self, ref: VenueOrderRef) -> dict[str, Any]:
        return self._in_session(lambda session: session.state(ref))

    def pending_fill_ids(self) -> list[str]:
        """The fills it will deliver to a gateway that starts now."""

        async def read(session: Session) -> list[str]:
            response = await session.http.get("/v1/updates")
            return [update["fill_id"] for update in response.raise_for_status().json()["updates"]]

        return self._in_session(read)

    def _in_session[T](self, work: Callable[[Session], Coroutine[Any, Any, T]]) -> T:
        async def run() -> T:
            async with (
                SimulatorVenue(self.url) as venue,
                httpx.AsyncClient(base_url=self.url) as http,
            ):
                return await work(Session(self._binance, venue, http))

        return self._portal.call(run)


async def _get_ready(session: Session) -> None:
    await until_up(session.http)
    await session.sync_books()


async def _wait_until_refused(session: Session) -> None:
    with contextlib.suppress(VenueRejectedError):
        await submit_until_refused(session)


@contextmanager
def live_simulator(tape: Path, bus: str | None = None) -> Iterator[LiveSimulator]:
    """Give a Simulator to run, whose market is a bid of 1 at 100 and an ask of 2 at 101."""
    binance = FakeBinance(is_ticking=False)
    with (
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(binance.running()),
    ):
        yield LiveSimulator(tape, portal, binance, bus)
