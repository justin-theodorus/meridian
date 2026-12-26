# An Order's trace is stored with it

One trace has to span an Order from its submit to the Ledger's posting. A fill can arrive hours after the submit, in another task and even in another gateway process, so the trace cannot travel in memory. The gateway stores the submit's W3C `traceparent` on the Order and that of each event in its outbox row. The relay passes it on as a Kafka message header, and the Ledger continues it. The event payload stays as it is, so tracing never changes what is booked. We considered linking separate traces for the submit and each fill, which would leave a reader to join them by hand.

A change to an Order always joins the Order's trace, also when a cancel or a Kill switch caused it. Those requests have a trace of their own next to it.

Spans are made by hand in `meridian.telemetry`, and automatic instrumentation, FastAPI's own included, is off. It records URLs, queries and exception messages, and the Binance client's URLs are signed while a client may put an API key anywhere. For the same reason the gateway ignores a `traceparent` that a client sends.

Metrics are served on a port of their own that is never published, because the gateway's port is public. Consumer lag is measured from Redpanda's offsets and not by the consumer, so that it keeps growing while the consumer is down. The recorder is the one exception: it runs on an instance of its own, so its metrics port is published there, on a private address that only the stack's Prometheus reaches. Its metrics name symbols and no Account.

Traces and metrics hold the IDs of every Account and are not covered by row-level security (ADR 0010). Only Grafana shows them, on the host's loopback address and behind a sign-in for the Operator.
