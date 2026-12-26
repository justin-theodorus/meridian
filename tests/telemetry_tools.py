"""Receives the traces and reads the metrics of services that run as processes."""

import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from processes import until


@dataclass(frozen=True)
class CollectedSpan:
    service: str
    name: str
    trace_id: str
    span_id: str
    parent_id: str
    is_error: bool
    attributes: dict[str, str]


class TraceCollector(ThreadingHTTPServer):
    """An OTLP endpoint that keeps what it is sent."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.bodies: list[bytes] = []
        self.spans: list[CollectedSpan] = []

    def environment(self) -> dict[str, str]:
        """What makes a service export here, soon enough for a test to wait for."""
        return {
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{self.server_address[1]}",
            "OTEL_BSP_SCHEDULE_DELAY": "50",
        }

    def wait_for(self, name: str, **attributes: str) -> CollectedSpan:
        def found() -> list[CollectedSpan]:
            return [
                each
                for each in list(self.spans)
                if each.name == name
                and all(each.attributes.get(f"meridian.{k}") == v for k, v in attributes.items())
            ]

        try:
            until(lambda: bool(found()), f"the span {name} {attributes} is exported")
        except AssertionError:
            print(*self.spans, sep="\n")
            raise
        return found()[0]

    def ancestors(self, span: CollectedSpan) -> list[tuple[str, str]]:
        """The service and name of the span and those above it, from the top of the trace."""
        by_id = {each.span_id: each for each in list(self.spans)}
        path = [span]
        while parent := by_id.get(path[-1].parent_id):
            path.append(parent)
        assert path[-1].parent_id == "", f"the parent of {path[-1]} was not exported"
        return [(each.service, each.name) for each in reversed(path)]


class _Handler(BaseHTTPRequestHandler):
    server: TraceCollector

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        request = ExportTraceServiceRequest.FromString(body)
        self.server.bodies.append(body)
        for resource in request.resource_spans:
            service = {each.key: each.value.string_value for each in resource.resource.attributes}
            for span in (span for scope in resource.scope_spans for span in scope.spans):
                self.server.spans.append(
                    CollectedSpan(
                        service=service["service.name"],
                        name=span.name,
                        trace_id=span.trace_id.hex(),
                        span_id=span.span_id.hex(),
                        parent_id=span.parent_span_id.hex(),
                        is_error=span.status.code == span.status.STATUS_CODE_ERROR,
                        attributes={each.key: each.value.string_value for each in span.attributes},
                    )
                )
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextmanager
def trace_collector() -> Iterator[TraceCollector]:
    with TraceCollector() as collector:
        thread = Thread(target=collector.serve_forever)
        thread.start()
        try:
            yield collector
        finally:
            collector.shutdown()
            thread.join()


def free_port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port: int = free.getsockname()[1]
        return port


def scrape(port: int) -> str:
    return httpx.get(f"http://127.0.0.1:{port}/metrics").raise_for_status().text


def sample(metrics: str, series: str) -> float:
    """The value of one series, named with its labels as Prometheus prints them."""
    [value] = [
        line.removeprefix(series) for line in metrics.splitlines() if line.startswith(series)
    ]
    return float(value)
