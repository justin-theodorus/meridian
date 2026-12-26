import os
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from socketserver import TCPServer
from threading import Thread

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import MetricsHandler

# With its retries. Well inside the 10 seconds Docker gives a stopping container.
_EXPORT_TIMEOUT_SECONDS = 2


@contextmanager
def telemetry(service: str) -> Iterator[None]:
    """Export this process's traces and serve its metrics until the context ends.

    Traces go to OTEL_EXPORTER_OTLP_ENDPOINT and metrics are served on MERIDIAN_METRICS_PORT. Each
    is off while its variable is not set. The metrics have a port of their own, without
    authentication, so never publish it. Use this once per process.
    """
    with _exported_traces(service), _served_metrics():
        yield


@contextmanager
def _exported_traces(service: str) -> Iterator[None]:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        yield
        return
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service}))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(timeout=_EXPORT_TIMEOUT_SECONDS))
    )
    trace.set_tracer_provider(provider)
    try:
        yield
    finally:
        provider.shutdown()


@contextmanager
def _served_metrics() -> Iterator[None]:
    port = os.environ.get("MERIDIAN_METRICS_PORT")
    if not port:
        yield
        return
    if not port.isdecimal() or not 0 < int(port) < 2**16:
        raise ValueError(f"MERIDIAN_METRICS_PORT must be a port number, got {port!r}")
    server = _MetricsServer(("0.0.0.0", int(port)), MetricsHandler)
    thread = Thread(target=server.serve_forever, name="metrics", daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class _MetricsServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer also looks up this machine's name, which can hold up the start by a minute.
        TCPServer.server_bind(self)
