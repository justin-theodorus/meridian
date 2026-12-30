"""Spans, and the W3C `traceparent` strings that carry a trace between processes and over time."""

import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_NS_PER_SECOND = 1_000_000_000

_tracer = trace.get_tracer("meridian")
_propagator = TraceContextTextMapPropagator()


@contextmanager
def span(
    name: str,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    parent: str | None = None,
    attributes: Mapping[str, str] | None = None,
) -> Iterator[Span]:
    """Trace the block, as a child of the `parent` traceparent if given, else of the current span.

    An exception marks the span as failed with only its type.
    """
    with _tracer.start_as_current_span(
        name,
        context=_context_of(parent),
        kind=kind,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as error:
            current.set_status(Status(StatusCode.ERROR, type(error).__name__))
            raise


def start_span(
    name: str,
    *,
    kind: SpanKind,
    parent: str | None = None,
    attributes: Mapping[str, str] | None = None,
    seconds_ago: float = 0,
) -> Span:
    """Start a span that the caller ends, without making it the current one.

    Without a `parent` it starts a trace, whatever the current span is. What it covers may have
    begun `seconds_ago`.
    """
    return _tracer.start_span(
        name,
        context=_context_of(parent) or Context(),
        kind=kind,
        attributes=attributes,
        start_time=time.time_ns() - round(seconds_ago * _NS_PER_SECOND),
    )


def describe_span(**ids: object) -> None:
    """Attach Meridian's own IDs, such as `order_id`, to the current span to find its trace by."""
    trace.get_current_span().set_attributes(
        {f"meridian.{name}": str(value) for name, value in ids.items()}
    )


def current_traceparent() -> str | None:
    return traceparent_of(trace.get_current_span())


def traceparent_of(traced: Span) -> str | None:
    carrier: dict[str, str] = {}
    _propagator.inject(carrier, trace.set_span_in_context(traced, Context()))
    return carrier.get("traceparent")


def order_traceparent(submit: str | None) -> str | None:
    """What continues the trace of an Order whose submit had this traceparent.

    That is the current span when it belongs to the Order's trace. A cancel or an engaged Kill
    switch has a trace of its own, and what it changes still belongs to the Order's.
    """
    current = current_traceparent()
    if submit is None or (current is not None and _trace_id(current) == _trace_id(submit)):
        return current
    return submit


def _trace_id(traceparent: str) -> str:
    return traceparent.split("-")[1]


def _context_of(traceparent: str | None) -> Context | None:
    if traceparent is None:
        return None
    return _propagator.extract({"traceparent": traceparent}, Context())
