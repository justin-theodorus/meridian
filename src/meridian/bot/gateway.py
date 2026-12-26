"""The gateway as one Bot sees it: two streams that outlive their connections, and safe submits."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import aclosing
from ipaddress import ip_address
from types import TracebackType
from typing import Self
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, InvalidURI, WebSocketException

from meridian.bot._messages import (
    REJECTED,
    AccountMessage,
    FillMessage,
    Order,
    OrderMessage,
    TickMessage,
    decode_account_message,
    to_amount,
)
from meridian.engine import SubmitOrder
from meridian.recorder import Backoff

SUBMIT_DEADLINE_SECONDS = 60.0
"""How long a submit is retried, which leaves time for a restart of the gateway."""
_REQUEST_TIMEOUT_SECONDS = 10
_CLOSE_TIMEOUT_SECONDS = 1
_INITIAL_BACKOFF_SECONDS = 0.1
_MAX_BACKOFF_SECONDS = 5
# A snapshot lists every open Order, and a tick every trade since the last one.
_MAX_MESSAGE_BYTES = 16 * 1024 * 1024
# The gateway's cursor from before an Account's first event.
_FIRST_CURSOR = "0"
_REFUSED_FOR_GOOD = frozenset({400, 401, 403, 404, 422})

logger = logging.getLogger(__name__)


class GatewayRefusedError(Exception):
    """The gateway refuses what the Bot asks, and would again: a wrong API key or Account."""


class SubmitUnansweredError(Exception):
    """The gateway did not answer a submit in time, so the Order may or may not exist."""


def require_http_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        # Not echoed, because it may hold a password.
        raise ValueError("the gateway needs an http or https URL")
    return url


def require_api_key(api_key: str) -> str:
    # Checked here because websockets puts a header it refuses, key and all, into its error.
    if not re.fullmatch(r"[!-~]+", api_key):
        raise ValueError("the API key has a space, a line break or another unusual character")
    return api_key


def _is_exposed(url: str) -> bool:
    """Whether others on the network could read what is sent there."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        is_local = ip_address(host).is_loopback
    except ValueError:
        is_local = host == "localhost"
    return parts.scheme == "http" and not is_local


class GatewayClient:
    def __init__(self, gateway_url: str, account_id: UUID, api_key: str) -> None:
        if _is_exposed(require_http_url(gateway_url)):
            logger.warning("The API key travels unencrypted; use https beyond a private network")
        self._headers = {"Authorization": f"Bearer {require_api_key(api_key)}"}
        self._account_id = account_id
        self._orders_path = f"/v1/accounts/{account_id}/orders"
        # http becomes ws, and https wss.
        self._stream_url = "ws" + gateway_url.rstrip("/").removeprefix("http")
        self._http = httpx.AsyncClient(
            base_url=gateway_url, headers=self._headers, timeout=_REQUEST_TIMEOUT_SECONDS
        )

    async def __aenter__(self) -> Self:
        await self._http.__aenter__()
        return self

    async def __aexit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._http.__aexit__(error_type, error, traceback)

    async def submit(self, order: SubmitOrder, idempotency_key: str) -> UUID | None:
        """Place the order once and return its ID, or None if the gateway refuses it.

        Without a clear answer the Order may exist, so the same request is sent again with the same
        Idempotency key. Raises ValueError for an order that no Venue could take.
        """
        body = {
            "symbol": order.symbol,
            "side": order.side.name,
            "type": "MARKET" if order.price is None else "LIMIT",
            "price": None if order.price is None else to_amount(order.price),
            "quantity": to_amount(order.quantity),
            "time_in_force": order.time_in_force.name,
        }
        clock = asyncio.get_running_loop().time
        deadline = clock() + SUBMIT_DEADLINE_SECONDS
        backoff = Backoff(_INITIAL_BACKOFF_SECONDS, _MAX_BACKOFF_SECONDS)
        while True:
            try:
                response = await self._http.post(
                    self._orders_path, json=body, headers={"Idempotency-Key": idempotency_key}
                )
            except httpx.TransportError as error:
                problem = repr(error)
            except asyncio.CancelledError:
                logger.warning("Stopped during submit %s, which may be placed", idempotency_key)
                raise
            else:
                if not response.is_server_error:
                    return _placed_order(response)
                problem = f"HTTP {response.status_code}: {response.text}"
            delay = backoff.next_delay()
            if clock() + delay > deadline:
                raise SubmitUnansweredError(
                    f"no answer to the submit with Idempotency key {idempotency_key} "
                    f"({problem}); check the Account's Orders before starting again"
                )
            logger.warning("Submit %s failed (%s); sending it again", idempotency_key, problem)
            await asyncio.sleep(delay)

    async def ticks(self, symbols: Collection[str]) -> AsyncGenerator[TickMessage]:
        query = urlencode([("symbol", symbol) for symbol in symbols])
        async with aclosing(self._messages(lambda: f"/v1/market?{query}")) as messages:
            async for text in messages:
                yield TickMessage.model_validate_json(text)

    async def venue(self) -> str:
        """The name of the Account's Venue."""
        response = await self._http.get(f"/v1/accounts/{self._account_id}")
        if not response.is_success:
            raise GatewayRefusedError(
                f"the gateway did not show the Account: HTTP {response.status_code}"
            )
        venue: str = response.json()["venue"]
        return venue

    async def history(self) -> list[OrderMessage | FillMessage]:
        """Every Order change and fill the Account has ever had, oldest first."""
        history: list[OrderMessage | FillMessage] = []
        async with aclosing(self._account_messages(_FIRST_CURSOR)) as messages:
            async for text in messages:
                match decode_account_message(text):
                    case OrderMessage() | FillMessage() as message:
                        history.append(message)
                    case None if json.loads(text)["type"] == "positions":
                        # Sent only once everything before it has been.
                        return history
                    case None:
                        pass
                    case _:
                        break
        raise GatewayRefusedError("the gateway no longer has the Account's whole history")

    async def account_changes(self) -> AsyncGenerator[AccountMessage]:
        """Every Order change and fill, starting with a snapshot. Reconnecting misses nothing."""
        async with aclosing(self._account_messages(None)) as messages:
            async for text in messages:
                message = decode_account_message(text)
                if message is not None:
                    yield message

    async def _account_messages(self, cursor: str | None) -> AsyncGenerator[str]:
        """The Account's stream from after the cursor, or from a snapshot without one."""

        def path() -> str:
            # Named so that an API key of another Account is refused at once.
            query = {"account_id": str(self._account_id)}
            return f"/v1/stream?{urlencode(query if cursor is None else query | {'after': cursor})}"

        async with aclosing(self._messages(path)) as messages:
            async for text in messages:
                yield text
                cursor = json.loads(text).get("cursor", cursor)

    async def _messages(self, path: Callable[[], str]) -> AsyncGenerator[str]:
        """Yield a stream's messages forever, reconnecting whenever the connection fails."""
        backoff = Backoff(_INITIAL_BACKOFF_SECONDS, _MAX_BACKOFF_SECONDS)
        while True:
            try:
                async with connect(
                    self._stream_url + path(),
                    additional_headers=self._headers,
                    max_size=_MAX_MESSAGE_BYTES,
                    close_timeout=_CLOSE_TIMEOUT_SECONDS,
                ) as connection:
                    while True:
                        text = await connection.recv(decode=True)
                        backoff.reset()
                        yield text
            except InvalidURI:
                raise
            except InvalidStatus as error:
                if error.response.status_code in _REFUSED_FOR_GOOD:
                    raise GatewayRefusedError(
                        f"the gateway refused a stream with HTTP {error.response.status_code}"
                    ) from error
                problem = str(error)
            except (OSError, WebSocketException) as error:
                problem = str(error) or type(error).__name__
            delay = backoff.next_delay()
            logger.warning("Stream lost (%s); reconnecting in %.1f s", problem, delay)
            await asyncio.sleep(delay)


def _placed_order(response: httpx.Response) -> UUID | None:
    match response.status_code:
        case httpx.codes.CREATED:
            order = Order.model_validate_json(response.content)
            if order.status == REJECTED:
                logger.warning("Order %s was rejected: %s", order.id, order.reason)
                return None
            return order.id
        case httpx.codes.LOCKED | httpx.codes.TOO_MANY_REQUESTS:
            logger.warning("The gateway took no order: %s", response.text)
            return None
        case httpx.codes.UNPROCESSABLE_ENTITY:
            raise ValueError(f"the gateway cannot take this order: {response.text}")
        case _:
            raise GatewayRefusedError(
                f"the gateway refused a submit with HTTP {response.status_code}: {response.text}"
            )
