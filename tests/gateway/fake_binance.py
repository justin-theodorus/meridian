"""The Binance spot testnet's account, order and user data stream APIs, as documented.

It checks keys, signatures and timestamps as Binance does. A market order fills at once; a limit
order rests until the test says what becomes of it.

Run by itself (`python tests/gateway/fake_binance.py <port> <WebSocket port>`), its balances follow
its fills and are large enough for a long run.
"""

import hashlib
import hmac
import json
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from threading import Event, RLock, Thread
from typing import Any, Self
from urllib.parse import parse_qsl, urlencode, urlsplit
from zlib import crc32

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import Server, ServerConnection, serve

RECV_WINDOW_MS = 5000

API_KEY = "FakeApiKey" * 6
API_SECRET = "FakeApiSecret" * 5
BINANCE_ACCOUNT = {
    "venue": "binance_testnet",
    "venue_credentials": {"api_key": API_KEY, "api_secret": API_SECRET},
}
MARKET_PRICE = "60000.00000000"
FINAL = ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH")

type Answer = tuple[int, bytes] | tuple[int, bytes, dict[str, str]]


@dataclass
class BinanceOrder:
    api_key: str
    order_id: int
    parameters: dict[str, str]
    status: str = "NEW"
    executed: Decimal = Decimal(0)
    expiry_reason: str | None = None
    trades: list[dict[str, Any]] = field(default_factory=list)

    @property
    def symbol(self) -> str:
        return self.parameters["symbol"]

    @property
    def client_order_id(self) -> str:
        return self.parameters["newClientOrderId"]

    @property
    def quantity(self) -> Decimal:
        return Decimal(self.parameters["quantity"])

    def as_json(self) -> dict[str, Any]:
        reason = {"expiryReason": self.expiry_reason} if self.expiry_reason else {}
        return {
            "symbol": self.symbol,
            "orderId": self.order_id,
            "orderListId": -1,
            "clientOrderId": self.client_order_id,
            "price": self.parameters.get("price", "0.00000000"),
            "origQty": self.parameters["quantity"],
            "executedQty": f"{self.executed:.8f}",
            "status": self.status,
            "timeInForce": self.parameters.get("timeInForce", "GTC"),
            "type": self.parameters["type"],
            "side": self.parameters["side"],
            **reason,
        }


class FakeBinance(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        first_id: int = 1,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        websocket_port: int = 0,
    ) -> None:
        """`first_id` is what order and trade IDs start at, also after a reset."""
        super().__init__((host, port), _Handler)
        self.balances: list[dict[str, str]] = [
            {"asset": "BTC", "free": "1.00000000", "locked": "0.00000000"},
            {"asset": "USDT", "free": "9000.50000000", "locked": "999.50000000"},
        ]
        self.settles_fills = False
        """Whether fills change the balances."""
        self.keys = {API_KEY: API_SECRET}
        self.account_ids = {API_KEY: 354937868}
        """The testnet account of each API key. A key that is not here has one of its own."""
        self.next_answer: Answer | None = None
        """Sent instead of checking the next request, which then does nothing."""
        self.next_order_answer: Answer | None = None
        """Sent for the next submit instead of its result."""
        self.is_next_order_placed = True
        """Whether the submit that gets `next_order_answer` is placed all the same."""
        self.hidden_trades = 0
        """How many of the coming trade history requests lag behind the orders."""
        self.stale_lookups = 0
        """How many of the coming order lookups miss what happened since the order was placed."""
        self.missed_lookups = 0
        """How many of the coming order lookups answer that there is no such order."""
        self.fill_before_cancel: str | None = None
        """The quantity that the next order to be canceled fills just before its cancel arrives."""
        self.requests = 0
        self.submits: list[dict[str, str]] = []
        self.orders: list[BinanceOrder] = []
        self._first_id = first_id
        self._order_ids = count(first_id)
        self._trade_ids = count(first_id)
        self._lock = RLock()
        self._streams: dict[ServerConnection, str] = {}
        self._websocket: Server = serve(self._serve_stream, host, websocket_port)
        self._serving = [
            Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}),
            Thread(target=self._websocket.serve_forever),
        ]

    def __enter__(self) -> Self:
        for thread in self._serving:
            thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.shutdown()
        self._websocket.shutdown()
        for thread in self._serving:
            thread.join()
        self.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    @property
    def websocket_url(self) -> str:
        return f"ws://127.0.0.1:{self._websocket.socket.getsockname()[1]}/ws-api/v3"

    # The script, called by the test.

    @property
    def streams(self) -> int:
        """How many user data streams are followed now."""
        return len(self._streams)

    def disconnect(self, *, announced: bool = False) -> None:
        """End every stream. What happens until the next one starts is not reported."""
        with self._lock:
            connections = list(self._streams)
            self._streams.clear()
        for connection in connections:
            if announced:
                self._send(
                    connection, json.dumps({"event": {"e": "serverShutdown", "E": _now_ms()}})
                )
            else:
                connection.close()

    def send_raw(self, message: str) -> None:
        for connection in list(self._streams):
            self._send(connection, message)

    def _send(self, connection: ServerConnection, message: str) -> None:
        try:
            connection.send(message)
        except ConnectionClosed:
            # A gateway that just stopped. Its stream misses this, as at Binance.
            self._streams.pop(connection, None)

    def order(self, client_order_id: str) -> BinanceOrder:
        """The newest order with this client order ID."""
        return next(each for each in self.orders[::-1] if each.client_order_id == client_order_id)

    def fill(
        self,
        client_order_id: str,
        quantity: str,
        *,
        price: str = MARKET_PRICE,
        fee: str = "0.00100000",
        fee_asset: str = "BNB",
        is_maker: bool | None = True,
    ) -> dict[str, Any]:
        """A resting order's fill by default. With None the testnet does not say which it was."""
        with self._lock:
            order = self.order(client_order_id)
            order.executed += Decimal(quantity)
            order.status = "FILLED" if order.executed == order.quantity else "PARTIALLY_FILLED"
            trade = {
                "symbol": order.symbol,
                "id": next(self._trade_ids),
                "orderId": order.order_id,
                "price": price,
                "qty": quantity,
                "commission": fee,
                "commissionAsset": fee_asset,
                "time": _now_ms(),
                "isBuyer": order.parameters["side"] == "BUY",
                **({} if is_maker is None else {"isMaker": is_maker}),
            }
            order.trades.append(trade)
            if self.settles_fills:
                self._settle(trade)
            self._report(order, "TRADE", trade=trade)
        return trade

    def _settle(self, trade: Mapping[str, Any]) -> None:
        sign = 1 if trade["isBuyer"] else -1
        quantity = Decimal(trade["qty"])
        self.credit(trade["symbol"].removesuffix("USDT"), sign * quantity)
        self.credit("USDT", -sign * quantity * Decimal(trade["price"]))
        self.credit(trade["commissionAsset"], -Decimal(trade["commission"]))

    def credit(self, asset: str, amount: Decimal) -> None:
        """Change what is free of an Asset."""
        with self._lock:
            held = {each["asset"]: each for each in self.balances}
            balance = held.get(asset, {"asset": asset, "free": "0", "locked": "0"})
            changed = {**balance, "free": f"{Decimal(balance['free']) + amount:.8f}"}
            self.balances = list({**held, asset: changed}.values())

    def trade_elsewhere(self, side: str = "BUY", quantity: str = "0.5") -> dict[str, Any]:
        """Trade on the Venue account without Meridian."""
        parameters = {
            "symbol": "BTCUSDT",
            "side": side,
            "type": "LIMIT",
            "quantity": quantity,
            "newClientOrderId": f"elsewhere-{len(self.orders)}",
        }
        with self._lock:
            self.orders.append(BinanceOrder(API_KEY, next(self._order_ids), parameters))
            return self.fill(parameters["newClientOrderId"], quantity, fee_asset="USDT")

    def end(self, client_order_id: str, status: str, reason: str | None = None) -> None:
        with self._lock:
            order = self.order(client_order_id)
            order.status, order.expiry_reason = status, reason
            if status == "CANCELED":
                # The stream then names the cancel request, and the order only as the original.
                self._report(order, "CANCELED", c="cancel-request-1", C=order.client_order_id)
            else:
                self._report(order, "TRADE_PREVENTION" if "MATCH" in status else "EXPIRED")

    def place_late(self, submit: dict[str, str]) -> None:
        """Let a submit through that got its answer earlier."""
        with self._lock:
            order = BinanceOrder(API_KEY, next(self._order_ids), submit)
            self.orders.append(order)
            self._report(order, "NEW")

    def reset(self, **balances: str) -> None:
        """Wipe everything but the API keys, grant `balances` and count IDs from the start again."""
        with self._lock:
            self.orders.clear()
            self._order_ids, self._trade_ids = count(self._first_id), count(self._first_id)
            self.hold(**(balances or {"BTC": "1", "USDT": "10000"}))

    def hold(self, *, locked_usdt: str = "0", **free: str) -> None:
        """Set the balances, which only fills change here, and only with `settles_fills`."""
        self.balances = [
            {"asset": asset, "free": amount, "locked": locked_usdt if asset == "USDT" else "0"}
            for asset, amount in free.items()
        ]

    # The API, called by the gateway.

    def answer(self, method: str, target: str, api_key: str | None) -> Answer:
        with self._lock:
            self.requests += 1
            scripted, self.next_answer = self.next_answer, None
            if scripted is not None:
                return scripted
            url = urlsplit(target)
            if url.path == "/api/v3/ticker/price":
                return _ok([{"symbol": "BTCUSDT", "price": MARKET_PRICE}])
            if api_key not in self.keys:
                return _error(401, -2015, "Invalid API-key, IP, or permissions for action.")
            signed, _, signature = url.query.rpartition("&signature=")
            if signature != _signature(self.keys[api_key], signed):
                return _error(400, -1022, "Signature for this request is not valid.")
            parameters = dict(parse_qsl(signed))
            if not _is_timely(parameters):
                return _error(
                    400, -1021, "Timestamp for this request is outside of the recvWindow."
                )
            match method, url.path:
                case "GET", "/api/v3/account":
                    return self._account(api_key, parameters)
                case "POST", "/api/v3/order":
                    return self._place(api_key, parameters)
                case "GET", "/api/v3/order":
                    return self._query(api_key, parameters)
                case "DELETE", "/api/v3/order":
                    return self._cancel(api_key, parameters)
                case "GET", "/api/v3/allOrders":
                    return _ok([order.as_json() for order in self._of(api_key, parameters)])
                case "GET", "/api/v3/myTrades":
                    return self._trades(api_key, parameters)
            return 404, b""

    def _account(self, api_key: str, parameters: Mapping[str, str]) -> Answer:
        balances = [
            balance
            for balance in self.balances
            if parameters.get("omitZeroBalances") != "true"
            or float(balance["free"]) + float(balance["locked"]) > 0
        ]
        return _ok(
            {
                "canTrade": True,
                "accountType": "SPOT",
                "balances": balances,
                "permissions": ["SPOT"],
                "uid": self.account_ids.get(api_key, crc32(api_key.encode())),
            }
        )

    def _place(self, api_key: str, parameters: dict[str, str]) -> Answer:
        self.submits.append(parameters)
        scripted, self.next_order_answer = self.next_order_answer, None
        if scripted is not None and not self.is_next_order_placed:
            return scripted
        needed = {"LIMIT": {"timeInForce", "price"}, "MARKET": set[str]()}[parameters["type"]]
        optional = {"timeInForce", "price"} & parameters.keys()
        if optional != needed:
            return _error(400, -1106, "Parameter 'timeInForce' sent when not required.")
        for name in ("quantity", "price"):
            if "." in parameters.get(name, "") and parameters[name].endswith("0"):
                return _error(400, -1111, f"Parameter '{name}' has too much precision.")
        # A client order ID can be used again once the order that has it is no longer open.
        if any(
            each.client_order_id == parameters["newClientOrderId"] and each.status not in FINAL
            for each in self._of(api_key, parameters)
        ):
            return _error(400, -2010, "Duplicate order sent.")
        order = BinanceOrder(api_key, next(self._order_ids), parameters)
        self.orders.append(order)
        self._report(order, "NEW")
        if order.parameters["type"] == "MARKET":
            is_buy = order.parameters["side"] == "BUY"
            asset = order.symbol.removesuffix("USDT") if is_buy else "USDT"
            self.fill(
                order.client_order_id, parameters["quantity"], fee_asset=asset, is_maker=False
            )
        return scripted or _ok({"symbol": order.symbol, "orderId": order.order_id})

    def _query(self, api_key: str, parameters: Mapping[str, str]) -> Answer:
        if self.missed_lookups:
            self.missed_lookups -= 1
            return _error(400, -2013, "Order does not exist.")
        for order in self._of(api_key, parameters)[::-1]:
            if order.client_order_id == parameters["origClientOrderId"]:
                stale = {}
                if self.stale_lookups:
                    self.stale_lookups -= 1
                    stale = {"status": "NEW", "executedQty": "0.00000000"}
                return _ok(order.as_json() | stale)
        return _error(400, -2013, "Order does not exist.")

    def _cancel(self, api_key: str, parameters: Mapping[str, str]) -> Answer:
        quantity, self.fill_before_cancel = self.fill_before_cancel, None
        if quantity is not None:
            self.fill(parameters["origClientOrderId"], quantity)
        for order in self._of(api_key, parameters):
            is_named = order.client_order_id == parameters["origClientOrderId"]
            if is_named and order.status not in FINAL:
                self.end(order.client_order_id, "CANCELED")
                return _ok(order.as_json())
        return _error(400, -2011, "Unknown order sent.")

    def _trades(self, api_key: str, parameters: Mapping[str, str]) -> Answer:
        if self.hidden_trades:
            self.hidden_trades -= 1
            return _ok([])
        trades = [
            trade
            for order in self._of(api_key, parameters)
            if parameters.get("orderId") in (None, str(order.order_id))
            for trade in order.trades
            if trade["id"] >= int(parameters["fromId"])
        ]
        return _ok(sorted(trades, key=lambda trade: trade["id"])[: int(parameters["limit"])])

    def _of(self, api_key: str, parameters: Mapping[str, str]) -> list[BinanceOrder]:
        return [
            order
            for order in self.orders
            if (order.api_key, order.symbol) == (api_key, parameters["symbol"])
        ]

    def _serve_stream(self, connection: ServerConnection) -> None:
        request = json.loads(connection.recv())
        parameters = {**request["params"]}
        signature = parameters.pop("signature")
        api_key = parameters["apiKey"]
        error = None
        if request["method"] != "userDataStream.subscribe.signature":
            error = {"code": -1000, "msg": "Unknown method."}
        elif api_key not in self.keys:
            error = {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}
        elif signature != _signature(self.keys[api_key], urlencode(sorted(parameters.items()))):
            error = {"code": -1022, "msg": "Signature for this request is not valid."}
        if error is not None:
            connection.send(json.dumps({"id": request["id"], "status": 400, "error": error}))
            return
        with self._lock:
            result = {"subscriptionId": 0}
            connection.send(json.dumps({"id": request["id"], "status": 200, "result": result}))
            self._streams[connection] = api_key
        try:
            for _ in connection:
                pass
        except ConnectionClosed:
            pass
        finally:
            self._streams.pop(connection, None)

    def _report(
        self,
        order: BinanceOrder,
        execution: str,
        *,
        trade: Mapping[str, Any] | None = None,
        **changes: str,
    ) -> None:
        trade = trade or {}
        event = {
            "e": "executionReport",
            "E": _now_ms(),
            "s": order.symbol,
            "c": order.client_order_id,
            "S": order.parameters["side"],
            "o": order.parameters["type"],
            "f": order.parameters.get("timeInForce", "GTC"),
            "q": order.parameters["quantity"],
            "C": "",
            "x": execution,
            "X": order.status,
            "r": "NONE",
            "i": order.order_id,
            "l": trade.get("qty", "0.00000000"),
            "z": f"{order.executed:.8f}",
            "L": trade.get("price", "0.00000000"),
            "n": trade.get("commission", "0"),
            "N": trade.get("commissionAsset"),
            "T": trade.get("time", _now_ms()),
            "t": trade.get("id", -1),
            "m": trade.get("isMaker") if trade else False,
            **({"eR": order.expiry_reason} if order.expiry_reason else {}),
            **changes,
        }
        position = {"e": "outboundAccountPosition", "E": _now_ms(), "u": _now_ms(), "B": []}
        for connection, api_key in list(self._streams.items()):
            if api_key == order.api_key:
                for each in (event, position):
                    self._send(connection, json.dumps({"subscriptionId": 0, "event": each}))


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _signature(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _is_timely(parameters: Mapping[str, str]) -> bool:
    age = _now_ms() - int(parameters["timestamp"])
    return -1000 < age <= int(parameters.get("recvWindow", RECV_WINDOW_MS))


def _ok(content: object) -> tuple[int, bytes]:
    return 200, json.dumps(content).encode()


def _error(status: int, code: int, message: str) -> tuple[int, bytes]:
    return status, json.dumps({"code": code, "msg": message}).encode()


class _Handler(BaseHTTPRequestHandler):
    server: FakeBinance

    def do_GET(self) -> None:
        answer = self.server.answer(self.command, self.path, self.headers.get("X-MBX-APIKEY"))
        status, body = answer[:2]
        headers = answer[2] if len(answer) == 3 else {}
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_DELETE = do_GET  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _run_until_killed(port: int, websocket_port: int) -> None:
    # Never the IDs of an earlier process, whose fills the gateway would take for these.
    first_id = time.time_ns() // 1_000_000
    with FakeBinance(
        host="0.0.0.0", port=port, websocket_port=websocket_port, first_id=first_id
    ) as binance:
        binance.settles_fills = True
        binance.hold(BTC="1000", USDT="100000000")
        Event().wait()


if __name__ == "__main__":
    _run_until_killed(int(sys.argv[1]), int(sys.argv[2]))
