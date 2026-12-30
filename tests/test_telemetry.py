import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from starlette.types import Message, Receive, Scope, Send
from telemetry_tools import free_port, scrape

from meridian.telemetry import (
    HttpTelemetry,
    current_traceparent,
    mark_received,
    order_traceparent,
    span,
    telemetry,
)

SUBMIT = f"00-{'a' * 32}-{'1' * 16}-01"
SAME_TRACE = f"00-{'a' * 32}-{'2' * 16}-01"
OTHER_TRACE = f"00-{'b' * 32}-{'3' * 16}-01"


def requests(method: str, route: str, status: int) -> float:
    labels = {"method": method, "route": route, "status": str(status)}
    return REGISTRY.get_sample_value("http_server_request_duration_seconds_count", labels) or 0


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(HttpTelemetry)

    @app.get("/failing/{item}")
    async def fail(item: str) -> None:
        raise RuntimeError(item)

    @app.get("/streaming")
    async def stream() -> StreamingResponse:
        async def parts() -> AsyncIterator[bytes]:
            yield b"one"
            yield b"two"

        return StreamingResponse(parts())

    @app.get("/background")
    async def work_later(background: BackgroundTasks) -> None:
        background.add_task(fail, "later")

    app.add_api_route("/healthz", lambda: None)
    return TestClient(app, raise_server_exceptions=False)


def test_requests_are_counted_once_by_route_and_status(client: TestClient) -> None:
    # The counts are the whole run's, and gateway tests also request paths without a route.
    unmatched = requests("GET", "unmatched", 404)

    assert client.get("/failing/secret").status_code == 500
    assert client.get("/streaming").text == "onetwo"
    client.get("/no/such/path")
    client.request("INVENTED", "/streaming")

    assert requests("GET", "/failing/{item}", 500) == 1
    assert requests("GET", "/streaming", 200) == 1
    assert requests("GET", "unmatched", 404) == unmatched + 1
    assert requests("OTHER", "/streaming", 405) == 1


def test_failure_after_the_response_does_not_change_its_status(client: TestClient) -> None:
    client.get("/background")

    assert requests("GET", "/background", 200) == 1
    assert requests("GET", "/background", 500) == 0


def test_health_checks_are_not_counted(client: TestClient) -> None:
    client.get("/healthz")

    assert requests("GET", "/healthz", 200) == 0


def test_request_started_from_another_requests_context_gets_its_own_trace() -> None:
    seen: list[str | None] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(current_traceparent())

    async def receive() -> Message:
        raise AssertionError("the app reads no body")

    async def send(message: Message) -> None:
        raise AssertionError("the app sends no response")

    # As uvicorn does for a pipelined request.
    with span("earlier request", parent=SUBMIT):
        scope = {"type": "http", "method": "GET", "path": "/"}
        asyncio.run(HttpTelemetry(app)(scope, receive, send))

    assert seen == [None]


def test_a_request_that_waited_further_out_is_measured_from_its_arrival() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["state"]["received_at"] == arrived

    async def receive_nothing() -> Message:
        raise AssertionError("the app does not read")

    async def send_nothing(message: Message) -> None:
        raise AssertionError("the app does not answer")

    scope: Scope = {"type": "http", "method": "GET", "path": "/"}
    arrived = mark_received(scope)
    asyncio.run(HttpTelemetry(app)(scope, receive_nothing, send_nothing))


@pytest.mark.parametrize(
    ("current", "submit", "expected"),
    [
        (SAME_TRACE, SUBMIT, SAME_TRACE),
        (OTHER_TRACE, SUBMIT, SUBMIT),
        (None, SUBMIT, SUBMIT),
        (OTHER_TRACE, None, OTHER_TRACE),
        (None, None, None),
    ],
)
def test_changes_to_an_order_stay_in_its_trace(
    current: str | None, submit: str | None, expected: str | None
) -> None:
    # Without an exporter a span only passes its parent on.
    with span("change", parent=current):
        assert order_traceparent(submit) == expected


def test_metrics_are_served_without_looking_up_the_machines_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def look_up(_: str = "") -> str:
        raise AssertionError("a slow DNS server would hold up the start of a service")

    port = free_port()
    monkeypatch.setattr("socket.getfqdn", look_up)
    monkeypatch.setenv("MERIDIAN_METRICS_PORT", str(port))

    with telemetry("test"):
        assert "http_server_request_duration_seconds" in scrape(port)


def test_malformed_metrics_port_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_METRICS_PORT", "metrics")
    with pytest.raises(ValueError, match="MERIDIAN_METRICS_PORT"), telemetry("test"):
        pass
