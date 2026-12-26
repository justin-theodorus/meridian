"""A client of the gateway's WebSockets that fails a test instead of waiting forever."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from anyio import fail_after
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from .trader import Trader

STREAM_URL = "wss://gateway.test/v1/stream"
MARKET_URL = "wss://gateway.test/v1/market"
TIMEOUT_SECONDS = 10


class AccountStream:
    def __init__(self, session: WebSocketTestSession) -> None:
        self._session = session

    def next(self) -> dict[str, Any]:
        async def receive() -> Any:
            with fail_after(TIMEOUT_SECONDS):
                return await self._session._send_rx.receive()

        message = self._session.portal.call(receive)
        if message["type"] == "websocket.close":
            raise WebSocketDisconnect(message["code"], message.get("reason"))
        content: dict[str, Any] = json.loads(message["text"])
        return content

    def until(self, kind: str) -> list[dict[str, Any]]:
        """Every message up to and including the next one of this type."""
        messages = [self.next()]
        while messages[-1]["type"] != kind:
            messages.append(self.next())
        return messages

    def until_order(self, status: str) -> list[dict[str, Any]]:
        messages = self.until("order")
        while messages[-1]["order"]["status"] != status:
            messages += self.until("order")
        return messages


@contextmanager
def streaming(
    client: TestClient, headers: dict[str, str] | None = None, /, **params: str
) -> Iterator[AccountStream]:
    with client.websocket_connect(STREAM_URL, params=params, headers=headers or {}) as session:
        yield AccountStream(session)


@contextmanager
def following(trader: Trader, **params: str) -> Iterator[AccountStream]:
    """Stream the trader's Account over their session."""
    with streaming(trader.client, account_id=trader.account_id, **params) as stream:
        yield stream


@contextmanager
def watching(
    client: TestClient, headers: dict[str, str] | None = None, /, *symbols: str
) -> Iterator[AccountStream]:
    """Stream the market of these symbols, or of all without any."""
    params = [("symbol", symbol) for symbol in symbols]
    with client.websocket_connect(MARKET_URL, params=params, headers=headers or {}) as session:
        yield AccountStream(session)


def events(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Orders by status and fills by quantity, in the order they came."""
    return [
        ("order", message["order"]["status"])
        if message["type"] == "order"
        else ("fill", message["fill"]["quantity"])
        for message in messages
        if message["type"] in ("order", "fill")
    ]
