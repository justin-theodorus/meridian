"""The Binance spot testnet's REST and WebSocket APIs. Meridian never talks to Binance mainnet.

https://github.com/binance/binance-spot-api-docs/tree/master/testnet documents both.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlencode

import httpx
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter, ValidationError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from meridian.gateway.venue import OrderType, Side, VenueCredentials, VenueOrder

TESTNET_URL = "https://testnet.binance.vision"
TESTNET_WEBSOCKET_URL = "wss://ws-api.testnet.binance.vision/ws-api/v3"
TIMEOUT_SECONDS = 10.0
RECEIVE_WINDOW_SECONDS = 5
"""The testnet drops a request that reaches it later than this after it was signed."""

_CLOSE_TIMEOUT_SECONDS = 1
_BUFFERED_EVENTS = 1024
_TRADES_PER_PAGE = 1000
_MAX_REASON_LENGTH = 200
_REASON_CODE = r"^\w{1,64}$"

# Invalid signature, unknown API key (which Binance does not document), malformed API key, and an
# API key that is refused or lacks the permission.
_CREDENTIAL_ERRORS = frozenset({-1022, -2008, -2014, -2015})
# Unknown error, disconnected, unexpected response, timeout and server busy.
_UNKNOWN_OUTCOME_ERRORS = frozenset({-1000, -1001, -1006, -1007, -1008})
# Blocked by the firewall, banned and rate limited: refused before the request was read.
_REFUSED_UNREAD = frozenset({403, 418, 429})
_NEW_ORDER_REJECTED = -2010
_TOO_MANY_ORDERS = -1015
_CANCEL_REJECTED = -2011
# The code also stands for refusals that leave the order open, such as a market that is closed.
_UNKNOWN_ORDER = "unknown order"
_NO_SUCH_ORDER = -2013

logger = logging.getLogger(__name__)
# At DEBUG, websockets logs every message, and the subscription carries the API key.
_websocket_logger = logging.getLogger(f"{__name__}.websocket")
_websocket_logger.setLevel(logging.INFO)


class CredentialsRefusedError(Exception):
    """The Venue does not accept these Venue credentials."""


class VenueUnavailableError(Exception):
    """The Venue gave no usable answer, so whether it did what was asked is unknown."""


class RequestRefusedError(Exception):
    """The Venue definitely did not do what was asked."""

    def __init__(self, reason: str, code: int | None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class DuplicateClientOrderIdError(Exception):
    """An open order already has this client order ID."""


class _Balance(BaseModel):
    asset: str = Field(min_length=1)
    free: Decimal = Field(ge=0)
    locked: Decimal = Field(ge=0)


class _AccountInformation(BaseModel):
    uid: int | None = None
    balances: list[_Balance]


class _Error(BaseModel):
    code: int
    msg: str = ""


@dataclass(frozen=True, slots=True)
class Holdings:
    venue_account_id: str | None
    """The same for every API key of the Venue account. None if the testnet left it out."""
    totals: dict[str, Decimal]
    """Everything the Venue account holds per Asset, including what open orders lock."""
    has_locked: bool
    """Whether an open order locks any of it."""


class OrderReport(BaseModel):
    """An order as the testnet has it now."""

    order_id: int = Field(alias="orderId")
    status: str
    executed_quantity: Decimal = Field(alias="executedQty", ge=0)
    expiry_reason: str | None = Field(alias="expiryReason", default=None, pattern=_REASON_CODE)


class Trade(BaseModel):
    """One of the Venue account's trades. `id` and `order_id` are unique per symbol only."""

    symbol: str
    id: int
    order_id: int = Field(alias="orderId")
    price: Decimal = Field(gt=0)
    quantity: Decimal = Field(alias="qty", gt=0)
    fee: Decimal = Field(alias="commission")
    fee_asset: str = Field(alias="commissionAsset", min_length=1)
    is_buyer: bool = Field(alias="isBuyer")
    is_maker: bool | None = Field(alias="isMaker", default=None)
    """Optional, because a fill must be recorded even if the testnet leaves this out."""
    traded_at: AwareDatetime = Field(alias="time")


class ExecutionReport(BaseModel):
    """One change of an order, from the user data stream."""

    symbol: str = Field(alias="s")
    order_id: int = Field(alias="i")
    client_order_id: str = Field(alias="c")
    canceled_client_order_id: str = Field(alias="C", default="")
    """On a cancel, the order's own ID, because `client_order_id` is then the cancel request's."""
    side: str = Field(alias="S")
    type: str = Field(alias="o")
    time_in_force: str = Field(alias="f")
    execution_type: str = Field(alias="x")
    status: str = Field(alias="X")
    expiry_reason: str | None = Field(alias="eR", default=None, pattern=_REASON_CODE)
    trade_id: int = Field(alias="t")
    price: Decimal = Field(alias="L")
    quantity: Decimal = Field(alias="l")
    cumulative_quantity: Decimal = Field(alias="z")
    fee: Decimal = Field(alias="n")
    fee_asset: str | None = Field(alias="N")
    is_maker: bool | None = Field(alias="m", default=None)
    transaction_time: AwareDatetime = Field(alias="T")

    @property
    def is_immediate(self) -> bool:
        """Whether the order never rests. Binance reports a market order as GTC."""
        return self.type == "MARKET" or self.time_in_force == "IOC"

    def trade(self) -> Trade | None:
        if self.execution_type != "TRADE":
            return None
        return Trade.model_validate(
            {
                "symbol": self.symbol,
                "id": self.trade_id,
                "orderId": self.order_id,
                "price": self.price,
                "qty": self.quantity,
                "commission": self.fee,
                "commissionAsset": self.fee_asset,
                "isBuyer": self.side == Side.BUY,
                "isMaker": self.is_maker,
                "time": self.transaction_time,
            }
        )


_Trades = TypeAdapter(list[Trade])


class BinanceTestnet:
    def __init__(self, url: str = TESTNET_URL, websocket_url: str = TESTNET_WEBSOCKET_URL) -> None:
        self._url = url
        self._websocket_url = websocket_url
        self._blocked_until = 0.0

    async def balances(self, credentials: VenueCredentials) -> dict[str, Decimal]:
        return (await self.holdings(credentials)).totals

    async def holdings(self, credentials: VenueCredentials) -> Holdings:
        try:
            content = await self._request(
                "GET", "/api/v3/account", {"omitZeroBalances": "true"}, credentials
            )
        except RequestRefusedError as refusal:
            if refusal.code in _CREDENTIAL_ERRORS:
                raise CredentialsRefusedError from None
            raise VenueUnavailableError(refusal.reason) from None
        try:
            account = _AccountInformation.model_validate_json(content)
        except ValidationError:
            raise _unusable("account information") from None
        totals = {balance.asset: balance.free + balance.locked for balance in account.balances}
        return Holdings(
            venue_account_id=None if account.uid is None else str(account.uid),
            totals={asset: total for asset, total in totals.items() if total},
            has_locked=any(balance.locked for balance in account.balances),
        )

    async def place_order(self, credentials: VenueCredentials, order: VenueOrder) -> None:
        """Return once the order is accepted. `RequestRefusedError` means that it never will be."""
        parameters = {
            "symbol": order.symbol.value,
            "side": order.side.value,
            "type": order.type.value,
            "quantity": _plain(order.quantity),
            "newClientOrderId": order.ref.venue_client_order_id,
            "newOrderRespType": "ACK",
        }
        if order.type is OrderType.LIMIT and order.price is not None:
            parameters |= {
                "timeInForce": order.time_in_force.value,
                "price": _plain(order.price),
            }
        try:
            await self._request("POST", "/api/v3/order", parameters, credentials)
        except RequestRefusedError as refusal:
            if refusal.code == _NEW_ORDER_REJECTED and "duplicate" in refusal.reason.lower():
                raise DuplicateClientOrderIdError(order.ref) from None
            raise

    async def find_order(
        self, credentials: VenueCredentials, symbol: str, client_order_id: str
    ) -> OrderReport | None:
        """Look an order up, open or not. None means the testnet says that it has no such order."""
        parameters = {"symbol": symbol, "origClientOrderId": client_order_id}
        try:
            content = await self._request("GET", "/api/v3/order", parameters, credentials)
        except RequestRefusedError as refusal:
            if refusal.code == _NO_SUCH_ORDER:
                return None
            raise
        try:
            return OrderReport.model_validate_json(content)
        except ValidationError:
            raise _unusable("order") from None

    async def cancel_order(
        self, credentials: VenueCredentials, symbol: str, client_order_id: str
    ) -> bool:
        """Cancel an open order. False means there was no such open order."""
        parameters = {"symbol": symbol, "origClientOrderId": client_order_id}
        try:
            await self._request("DELETE", "/api/v3/order", parameters, credentials)
        except RequestRefusedError as refusal:
            if refusal.code == _CANCEL_REJECTED and _UNKNOWN_ORDER in refusal.reason.lower():
                return False
            raise
        return True

    async def trades(
        self, credentials: VenueCredentials, symbol: str, *, order_id: int | None = None
    ) -> list[Trade]:
        """The Venue account's trades since the last Venue reset, or only one order's, by ID."""
        parameters = {"symbol": symbol, "limit": str(_TRADES_PER_PAGE)}
        if order_id is not None:
            parameters["orderId"] = str(order_id)
        trades: list[Trade] = []
        while True:
            first = trades[-1].id + 1 if trades else 0
            content = await self._request(
                "GET", "/api/v3/myTrades", {**parameters, "fromId": str(first)}, credentials
            )
            try:
                page = _Trades.validate_json(content)
            except ValidationError:
                raise _unusable("trades") from None
            if any(trade.id < first for trade in page):
                raise _unusable("page of trades")
            trades = [*trades, *page]
            if len(page) < _TRADES_PER_PAGE:
                return trades

    @asynccontextmanager
    async def execution_reports(
        self, credentials: VenueCredentials
    ) -> AsyncIterator[AsyncIterator[ExecutionReport]]:
        """Follow the Venue account's orders from the moment the context is entered.

        The reports end when the testnet ends the stream, and raise `VenueUnavailableError` when it
        breaks. What happens until the next stream starts is not reported.
        """
        try:
            async with connect(
                self._websocket_url,
                close_timeout=_CLOSE_TIMEOUT_SECONDS,
                max_queue=_BUFFERED_EVENTS,
                logger=_websocket_logger,
            ) as connection:
                async with asyncio.timeout(TIMEOUT_SECONDS):
                    await _subscribe(connection, credentials)
                yield _reports(connection)
        except (OSError, TimeoutError, WebSocketException) as error:
            raise VenueUnavailableError(f"user data stream: {type(error).__name__}") from None

    async def _request(
        self,
        method: str,
        path: str,
        parameters: Mapping[str, str],
        credentials: VenueCredentials,
    ) -> bytes:
        if (wait := self._blocked_until - time.monotonic()) > 0:
            raise RequestRefusedError(f"rate limited for another {wait:.0f} s", None)
        query = urlencode(
            {**parameters, "recvWindow": RECEIVE_WINDOW_SECONDS * 1000, "timestamp": _now_ms()}
        )
        # A new connection each time: a kept one may be closed under an order, whose outcome would
        # then be unknown.
        try:
            async with (
                asyncio.timeout(TIMEOUT_SECONDS),
                httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client,
            ):
                response = await client.request(
                    method,
                    f"{self._url}{path}?{query}&signature={_sign(query, credentials)}",
                    headers={"X-MBX-APIKEY": credentials.api_key},
                )
        except (httpx.HTTPError, TimeoutError) as error:
            logger.warning("The Binance testnet is unreachable: %s", type(error).__name__)
            raise VenueUnavailableError(f"unreachable: {type(error).__name__}") from None
        if response.status_code == httpx.codes.OK:
            return response.content
        raise self._failure(response)

    def _failure(self, response: httpx.Response) -> Exception:
        status = response.status_code
        try:
            error = _Error.model_validate_json(response.content)
        except ValidationError:
            error = None
        code = error.code if error else None
        logger.warning("The Binance testnet answered HTTP %d, code %s", status, code)
        # Ignoring Retry-After gets the whole IP address banned. Too many orders is no request rate
        # limit, and concerns one Venue account only.
        retry_after = response.headers.get("Retry-After", "")
        if status in (418, 429) and code != _TOO_MANY_ORDERS and retry_after.isdecimal():
            self._blocked_until = time.monotonic() + int(retry_after)
        is_refused = status in _REFUSED_UNREAD or (
            400 <= status < 500 and code is not None and code not in _UNKNOWN_OUTCOME_ERRORS
        )
        # It is shown to the User and stored, and Postgres takes no NUL.
        text = "".join(filter(str.isprintable, error.msg)) if error else ""
        reason = text[:_MAX_REASON_LENGTH] or f"HTTP {status}"
        return RequestRefusedError(reason, code) if is_refused else VenueUnavailableError(reason)


async def _subscribe(connection: ClientConnection, credentials: VenueCredentials) -> None:
    # Signed in alphabetical order.
    parameters = {"apiKey": credentials.api_key, "timestamp": _now_ms()}
    signature = _sign(urlencode(parameters), credentials)
    request = {
        "id": 1,
        "method": "userDataStream.subscribe.signature",
        "params": {**parameters, "signature": signature},
    }
    await connection.send(json.dumps(request))
    answer = json.loads(await connection.recv())
    if answer.get("status") != httpx.codes.OK:
        code = answer.get("error", {}).get("code")
        raise VenueUnavailableError(f"user data stream refused, code {code}")


async def _reports(connection: ClientConnection) -> AsyncIterator[ExecutionReport]:
    async for message in connection:
        event = json.loads(message).get("event", {})
        match event.get("e"):
            case "executionReport":
                try:
                    yield ExecutionReport.model_validate(event)
                except ValidationError:
                    raise _unusable("execution report") from None
            case "serverShutdown" | "eventStreamTerminated":
                return


def _unusable(what: str) -> VenueUnavailableError:
    logger.error("The Binance testnet sent an unusable %s", what)
    return VenueUnavailableError(f"unusable {what}")


def _sign(payload: str, credentials: VenueCredentials) -> str:
    return hmac.new(credentials.api_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _plain(value: Decimal) -> str:
    """Without trailing zeros, which Binance counts as precision, or an exponent."""
    return format(value.normalize(), "f")
