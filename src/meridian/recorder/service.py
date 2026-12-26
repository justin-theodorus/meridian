"""The recorder's sockets: stream connection, REST snapshots and the Tape's sync timer.

Everything decided from a message's content lives in the normalizer and in Recording.
"""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Self
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidURI, WebSocketException

from meridian.recorder._backoff import Backoff
from meridian.recorder.recording import Recording, RecordingObserver

logger = logging.getLogger(__name__)

# Binance's hosts for public market data only; no trading is possible through them.
DEFAULT_STREAM_URL = "wss://data-stream.binance.vision"
DEFAULT_REST_URL = "https://data-api.binance.vision"
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT")

_SNAPSHOT_LEVELS = 5000
_REST_TIMEOUT_SECONDS = 10
_SYNC_CHECK_SECONDS = 0.1
# Well inside the 10 seconds Docker gives a stopping container, even when the peer is gone.
_CLOSE_TIMEOUT_SECONDS = 1


class FeedReceiver(Protocol):
    """What becomes of the feed. `Recording` is the recorder's."""

    def on_message(self, raw: bytes, receive_ts_ns: int) -> None: ...

    def on_snapshot(self, symbol: str, raw: bytes, receive_ts_ns: int) -> bool:
        """Return whether the snapshot resynced the book."""

    def symbols_to_resync(self) -> tuple[str, ...]:
        """Symbols whose book needs a REST snapshot, and can use one now."""

    def on_disconnect(self) -> None:
        """The stream was lost, and whatever is sent until it is back never arrives."""


@dataclass(frozen=True, slots=True)
class RecorderConfig:
    tape_directory: Path
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    stream_url: str = DEFAULT_STREAM_URL
    rest_url: str = DEFAULT_REST_URL
    initial_backoff_seconds: float = 0.5
    max_backoff_seconds: float = 60
    stable_connection_seconds: float = 60
    """A connection that lasted this long resets the reconnect backoff."""
    silence_timeout_seconds: float = 30
    """Reconnect when no message arrives for this long, though the connection looks alive."""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        try:
            tape_directory = Path(env["MERIDIAN_TAPE_DIR"])
        except KeyError:
            raise ValueError("MERIDIAN_TAPE_DIR must name the Tape directory") from None
        symbols = tuple(
            symbol.strip().upper()
            for symbol in env.get("MERIDIAN_SYMBOLS", ",".join(DEFAULT_SYMBOLS)).split(",")
        )
        if not all(symbol.isascii() and symbol.isalnum() for symbol in symbols):
            raise ValueError(f"MERIDIAN_SYMBOLS must be comma-separated symbols, got {symbols}")
        return cls(
            tape_directory=tape_directory,
            symbols=symbols,
            stream_url=_url(env, "MERIDIAN_STREAM_URL", DEFAULT_STREAM_URL, ("ws", "wss")),
            rest_url=_url(env, "MERIDIAN_REST_URL", DEFAULT_REST_URL, ("http", "https")),
        )

    @property
    def streams_url(self) -> str:
        streams = "/".join(
            f"{symbol.lower()}@{stream}"
            for symbol in self.symbols
            for stream in ("depth@100ms", "trade")
        )
        return f"{self.stream_url}/stream?streams={streams}"


def _url(env: Mapping[str, str], name: str, default: str, schemes: tuple[str, ...]) -> str:
    value = env.get(name, default)
    url = urlsplit(value)
    if url.scheme not in schemes or not url.hostname:
        raise ValueError(f"{name} must be a {' or '.join(schemes)} URL, got {value!r}")
    return value


async def record(config: RecorderConfig, observer: RecordingObserver | None = None) -> None:
    """Record until cancelled, or until the Tape cannot be written."""
    with Recording.open(config.tape_directory, config.symbols, observer) as recording:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(follow_feed(config, recording))
            tasks.create_task(_sync_tape(recording))


async def follow_feed(config: RecorderConfig, receiver: FeedReceiver) -> None:
    """Hand Binance's messages to `receiver` until cancelled, or until it raises."""
    resync_needed = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_stream(config, receiver, resync_needed))
        tasks.create_task(_resync(config, receiver, resync_needed))


async def _stream(
    config: RecorderConfig, receiver: FeedReceiver, resync_needed: asyncio.Event
) -> None:
    async with aclosing(_messages(config, receiver)) as messages:
        async for raw in messages:
            receiver.on_message(raw, time.time_ns())
            if receiver.symbols_to_resync():
                resync_needed.set()


async def _messages(config: RecorderConfig, receiver: FeedReceiver) -> AsyncGenerator[bytes]:
    """Yield stream messages forever, reconnecting with backoff whenever the connection fails."""
    backoff = Backoff(config.initial_backoff_seconds, config.max_backoff_seconds)
    while True:
        started = time.monotonic()
        try:
            async with connect(
                config.streams_url, close_timeout=_CLOSE_TIMEOUT_SECONDS
            ) as connection:
                logger.info("Stream connected to %s", config.streams_url)
                while True:
                    async with asyncio.timeout(config.silence_timeout_seconds):
                        raw = await connection.recv(decode=False)
                    yield raw
        except InvalidURI:
            raise
        except (OSError, WebSocketException) as error:
            reason = str(error) or type(error).__name__
        receiver.on_disconnect()
        if time.monotonic() - started >= config.stable_connection_seconds:
            backoff.reset()
        delay = backoff.next_delay()
        logger.warning("Stream disconnected (%s); reconnecting in %.1f s", reason, delay)
        await asyncio.sleep(delay)


async def _resync(
    config: RecorderConfig, receiver: FeedReceiver, resync_needed: asyncio.Event
) -> None:
    backoff = Backoff(config.initial_backoff_seconds, config.max_backoff_seconds)
    async with httpx.AsyncClient(base_url=config.rest_url, timeout=_REST_TIMEOUT_SECONDS) as rest:
        while True:
            await resync_needed.wait()
            resync_needed.clear()
            while symbols := receiver.symbols_to_resync():
                retry_after = 0.0
                for symbol in symbols:
                    retry_after = await _fetch_snapshot(rest, receiver, symbol)
                    if retry_after:
                        break
                if receiver.symbols_to_resync():
                    await asyncio.sleep(max(backoff.next_delay(), retry_after))
            backoff.reset()


async def _fetch_snapshot(rest: httpx.AsyncClient, receiver: FeedReceiver, symbol: str) -> float:
    """Try once to resync a symbol; return the seconds Binance asks to wait, 0 unless it refused."""
    try:
        response = await rest.get(
            "/api/v3/depth", params={"symbol": symbol, "limit": _SNAPSHOT_LEVELS}
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        logger.warning("%s snapshot refused with HTTP %d", symbol, error.response.status_code)
        return _retry_after(error.response)
    except httpx.HTTPError as error:
        logger.warning("%s snapshot failed: %r", symbol, error)
        return 0
    if not receiver.on_snapshot(symbol, response.content, time.time_ns()):
        logger.warning("%s snapshot was unusable", symbol)
        return 0
    logger.info("Resynced %s from a snapshot", symbol)
    return 0


def _retry_after(response: httpx.Response) -> float:
    """Seconds Binance asks to wait; ignoring it on a 429 or 418 lengthens an IP ban."""
    value = response.headers.get("Retry-After", "")
    return float(value) if value.isdecimal() else 0


async def _sync_tape(recording: Recording) -> None:
    """Hold the Tape's fsync window while no message arrives to trigger it."""
    while True:
        await asyncio.sleep(_SYNC_CHECK_SECONDS)
        recording.sync_if_due()
