"""Runs a Bot against a test's gateway over real sockets, which the test can cut."""

import asyncio
from collections.abc import Callable, Collection, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from enum import Enum, auto
from queue import Empty, Queue
from urllib.parse import urlsplit
from uuid import UUID

import uvicorn
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient
from processes import until

from meridian.backtest import Strategy, Subscription, Tick, Trading
from meridian.bot import run_bot
from meridian.engine import OrderFilled

from .trader import Trader

TIMEOUT_SECONDS = 10


@contextmanager
def listening(client: TestClient) -> Iterator[str]:
    """Serve the client's running gateway on a socket too, and give its address."""
    assert client.portal is not None
    config = uvicorn.Config(client.app, port=0, lifespan="off", log_config=None)
    server = uvicorn.Server(config)
    serving = client.portal.start_task_soon(server.serve)
    try:
        until(lambda: server.started or serving.done(), "the gateway listens")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        serving.result(TIMEOUT_SECONDS)


class Cut(Enum):
    BEFORE_THE_GATEWAY = auto()
    BEFORE_THE_ANSWER = auto()


class Network:
    """What lies between a Bot and the gateway. It drops connections when told to."""

    def __init__(self, gateway_url: str) -> None:
        self._gateway = urlsplit(gateway_url)
        self._clients: set[asyncio.StreamWriter] = set()
        self.url = ""
        self.submit_cuts: list[Cut] = []
        """Where the next submits lose their connection, one each."""
        self.submits: list[bytes] = []
        """Every request to place an Order, as sent."""

    @contextmanager
    def running(self) -> Iterator[None]:
        with start_blocking_portal() as portal:
            self._portal = portal
            server = portal.call(asyncio.start_server, self._handle, "127.0.0.1", 0)
            self.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            try:
                yield
            finally:
                portal.call(server.close)
                self.cut_all()

    def cut_all(self) -> None:
        def cut() -> None:
            for client in self._clients:
                client.transport.abort()

        self._portal.call(cut)

    async def _handle(self, reader: asyncio.StreamReader, client: asyncio.StreamWriter) -> None:
        self._clients.add(client)
        try:
            gateway_reader, gateway = await asyncio.open_connection(
                self._gateway.hostname, self._gateway.port
            )
            is_answer_lost = asyncio.Event()

            async def forward_requests() -> None:
                while data := await reader.read(65536):
                    if data.startswith(b"POST "):
                        while b"\r\n\r\n{" not in data or not data.endswith(b"}"):
                            data += await reader.read(65536)
                        self.submits.append(data)
                        cut = self.submit_cuts.pop(0) if self.submit_cuts else None
                        if cut is Cut.BEFORE_THE_GATEWAY:
                            client.transport.abort()
                            return
                        if cut is Cut.BEFORE_THE_ANSWER:
                            is_answer_lost.set()
                    gateway.write(data)

            async def forward_answers() -> None:
                while data := await gateway_reader.read(65536):
                    if is_answer_lost.is_set():
                        client.transport.abort()
                        return
                    client.write(data)

            both = [asyncio.create_task(each()) for each in (forward_requests, forward_answers)]
            await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            for task in both:
                task.cancel()
            await asyncio.gather(*both, return_exceptions=True)
            gateway.close()
        finally:
            self._clients.discard(client)
            client.close()


def idempotency_keys(submits: Collection[bytes]) -> list[bytes]:
    return [
        line.partition(b": ")[2]
        for submit in submits
        for line in submit.split(b"\r\n")
        if line.lower().startswith(b"idempotency-key:")
    ]


class Probe(Strategy):
    """Logs what it is given, and does what the test asks at the next tick."""

    def __init__(
        self, *, subscription: Subscription | None = None, timer_interval_ns: int | None = None
    ) -> None:
        self.subscription = subscription or Subscription()
        self.timer_interval_ns = timer_interval_ns
        self.ticks: Queue[Tick] = Queue()
        self.fills: Queue[OrderFilled] = Queue()
        self.timers: Queue[int] = Queue()
        self._actions: Queue[tuple[Callable[[Trading], object], Future[object]]] = Queue()

    def at_next_tick(self, action: Callable[[Trading], object]) -> Future[object]:
        done: Future[object] = Future()
        self._actions.put((action, done))
        return done

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        self.ticks.put(tick)
        try:
            action, done = self._actions.get_nowait()
        except Empty:
            return
        try:
            done.set_result(action(trading))
        except BaseException as error:
            done.set_exception(error)
            raise

    def on_fill(self, fill: OrderFilled, trading: Trading) -> None:
        self.fills.put(fill)

    def on_timer(self, trading: Trading) -> None:
        self.timers.put(trading.now_ns)


def new_api_key(trader: Trader) -> str:
    created = trader.client.post(f"/v1/accounts/{trader.account_id}/api-keys")
    assert created.status_code == 201, created.text
    secret: str = created.json()["secret"]
    return secret


@contextmanager
def running_bot(
    strategy: Strategy, url: str, account_id: str, api_key: str, *symbols: str
) -> Iterator[Future[None]]:
    """Run a Bot until the end of the `with`. The Future ends early if the Bot fails."""

    async def run() -> None:
        await run_bot(
            strategy,
            symbols or ("BTCUSDT",),
            gateway_url=url,
            account_id=UUID(account_id),
            api_key=api_key,
        )

    with start_blocking_portal() as portal:
        bot = portal.start_task_soon(run)
        try:
            yield bot
        finally:
            bot.cancel()
