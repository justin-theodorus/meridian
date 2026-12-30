"""One span and one latency measurement per HTTP request."""

import time

from fastapi import Request
from fastapi.telemetry import TelemetryConfig
from opentelemetry.trace import SpanKind, Status, StatusCode, use_span
from prometheus_client import Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from meridian.telemetry._tracing import start_span

_METHODS = frozenset({"DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"})
_FIRST_SERVER_ERROR = 500

FASTAPI_TELEMETRY_OFF: TelemetryConfig = {
    "tracing": False,
    "metrics": False,
    "logs": False,
    "auto_configure": False,
}
"""For every app. FastAPI's own telemetry records paths, queries and exception messages, which can
hold secrets, and continues a trace that a client names."""

REQUEST_DURATION = Histogram(
    "http_server_request_duration_seconds",
    "Time from the start of a request to the end of its response",
    ["method", "route", "status"],
    buckets=(0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)


class HttpTelemetry:
    """ASGI middleware. Health checks and WebSockets are not measured.

    A trace always starts here: a client's own `traceparent` is ignored, as anyone can send one.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/healthz":
            await self._app(scope, receive, send)
            return
        started = mark_received(scope)
        method = scope["method"] if scope["method"] in _METHODS else "OTHER"
        status = _FIRST_SERVER_ERROR
        is_finished = False

        # Never the current context: uvicorn runs a pipelined request in that of the one before.
        request_span = start_span(
            method, kind=SpanKind.SERVER, seconds_ago=time.perf_counter() - started
        )

        def finish() -> None:
            nonlocal is_finished
            if is_finished:
                return
            is_finished = True
            route = _route(scope)
            measure_request(method, route, status, started)
            request_span.update_name(f"{method} {route}")
            request_span.set_attributes(
                {
                    "http.request.method": method,
                    "http.route": route,
                    "http.response.status_code": status,
                }
            )
            if status >= _FIRST_SERVER_ERROR:
                request_span.set_status(Status(StatusCode.ERROR))
            request_span.end()

        async def send_and_measure(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
            # The app itself returns only after its background tasks, which are not the response.
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                finish()

        try:
            with use_span(request_span, record_exception=False, set_status_on_exception=False):
                await self._app(scope, receive, send_and_measure)
        finally:
            finish()


def mark_received(scope: Scope) -> float:
    """Say that the request has arrived, unless a middleware further out has said so before."""
    received: float = scope.setdefault("state", {}).setdefault("received_at", time.perf_counter())
    return received


def measure_request(method: str, route: str, status: int, started: float) -> None:
    """Count a request that ends now. For one that never gets to `HttpTelemetry`."""
    REQUEST_DURATION.labels(method, route, status).observe(time.perf_counter() - started)


def received_at(request: Request) -> float:
    """When the request arrived, on the clock of `time.perf_counter`."""
    received: float = request.state.received_at
    return received


def _route(scope: Scope) -> str:
    """The path's template. The path itself would make a new time series for every ID in it."""
    return getattr(scope.get("route"), "path", None) or "unmatched"
