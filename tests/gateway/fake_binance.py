"""The Binance spot testnet's account endpoint, checking keys and signatures as Binance does."""

import hashlib
import hmac
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

RECV_WINDOW_MS = 5000

API_KEY = "FakeApiKey" * 6
API_SECRET = "FakeApiSecret" * 5
BINANCE_ACCOUNT = {
    "venue": "binance_testnet",
    "venue_credentials": {"api_key": API_KEY, "api_secret": API_SECRET},
}


class FakeBinance(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.balances: list[dict[str, str]] = [
            {"asset": "BTC", "free": "1.00000000", "locked": "0.00000000"},
            {"asset": "USDT", "free": "9000.50000000", "locked": "999.50000000"},
        ]
        self.next_answer: tuple[int, bytes] | None = None
        """Sent instead of checking the next request."""
        self.requests = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def answer(self, target: str, api_key: str | None) -> tuple[int, bytes]:
        self.requests += 1
        scripted, self.next_answer = self.next_answer, None
        if scripted is not None:
            return scripted
        url = urlsplit(target)
        if url.path != "/api/v3/account":
            return 404, b""
        if api_key != API_KEY:
            return _error(401, -2015, "Invalid API-key, IP, or permissions for action.")
        signed, _, signature = url.query.rpartition("&signature=")
        expected = hmac.new(API_SECRET.encode(), signed.encode(), hashlib.sha256).hexdigest()
        if signature != expected:
            return _error(400, -1022, "Signature for this request is not valid.")
        parameters = parse_qs(signed)
        if abs(time.time() * 1000 - int(parameters["timestamp"][0])) > RECV_WINDOW_MS:
            return _error(400, -1021, "Timestamp for this request is outside of the recvWindow.")
        balances = [
            balance
            for balance in self.balances
            if parameters.get("omitZeroBalances") != ["true"]
            or float(balance["free"]) + float(balance["locked"]) > 0
        ]
        account: dict[str, Any] = {
            "canTrade": True,
            "accountType": "SPOT",
            "balances": balances,
            "permissions": ["SPOT"],
            "uid": 354937868,
        }
        return 200, json.dumps(account).encode()


def _error(status: int, code: int, message: str) -> tuple[int, bytes]:
    return status, json.dumps({"code": code, "msg": message}).encode()


class _Handler(BaseHTTPRequestHandler):
    server: FakeBinance

    def do_GET(self) -> None:
        status, body = self.server.answer(self.path, self.headers.get("X-MBX-APIKEY"))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass
