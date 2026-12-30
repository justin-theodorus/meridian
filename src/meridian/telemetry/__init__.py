"""Traces and metrics of Meridian's services.

Nothing here records a request's headers, query or body, a URL or an exception's message, because
any of them may carry an API key, a session token or Venue credentials. Keep it so for new spans and
metrics: only IDs, names from a fixed list and numbers.
"""

from meridian.telemetry._http import (
    FASTAPI_TELEMETRY_OFF,
    HttpTelemetry,
    mark_received,
    measure_request,
    received_at,
)
from meridian.telemetry._service import telemetry
from meridian.telemetry._tracing import (
    current_traceparent,
    describe_span,
    order_traceparent,
    span,
    start_span,
    traceparent_of,
)

__all__ = [
    "FASTAPI_TELEMETRY_OFF",
    "HttpTelemetry",
    "current_traceparent",
    "describe_span",
    "mark_received",
    "measure_request",
    "order_traceparent",
    "received_at",
    "span",
    "start_span",
    "telemetry",
    "traceparent_of",
]
