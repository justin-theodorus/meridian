# SLOs and error budgets

What the gateway and the Ledger promise, how it is measured, and how much of it may go wrong. The
numbers are on the dashboard **Meridian SLOs** in Grafana; `deploy/prometheus/rules.yml` computes
them.

**Meridian has no real users.** Its traffic comes from the Operator, Bots, load tests and chaos runs. So
the targets are a design choice, not a promise to anyone, and nobody is paged when a budget runs
out. The budgets show whether a change or a fault made the stack worse than it is meant to be.

## The SLOs

| SLO | Objective | A good event, or good time | Metric |
| --- | --- | --- | --- |
| `gateway-availability` | 99.5% | Time in which Prometheus can scrape the gateway | `up{job="gateway"}` |
| `gateway-requests` | 99.9% | An HTTP request not answered with a 5xx status | `http_server_request_duration_seconds` of the gateway |
| `gateway-latency` | 99% | An Order on the Simulator accepted within 50 ms of the submit's arrival | `meridian_order_to_ack_seconds` |
| `gateway-answers` | 99.9% | A send that got an answer from the Venue, accepted or rejected | `meridian_order_sends_total` |
| `gateway-publishing` | 99% | An event on the topic `fills` within 1 second of its transaction's start | `meridian_outbox_publish_delay_seconds` |
| `ledger-booking` | 99.5% | Time in which no event has waited on the bus for more than 1 minute | `redpanda_kafka_max_offset`, `redpanda_kafka_consumer_group_committed_offset` |
| `ledger-reads` | 99.9% | A request to the Ledger's API not answered with a 5xx status | `http_server_request_duration_seconds` of `ledger-api` |

Why these targets:

- **50 ms at 99%** is the project's own latency goal, a p99 order-to-ack under 50 ms. Orders on the
  Binance testnet are left out, because most of their latency is the distance to Binance.
- **Requests** counts a submit that was [refused for overload](runbooks/overload.md) as failed. The
  gateway did what it should, but the User still has no Order. Without it, a gateway that turns most
  Orders away would look perfect. `gateway-latency` covers only the Orders it took.
- **Answers** has a tight target because each send without an answer leaves an Order in PENDING_SEND
  that someone may have to [act on](runbooks/README.md#orders-without-an-answer). It covers both
  Venues, so an outage of the testnet uses this budget too.
- **Publishing** and **booking** split the way of a fill from the gateway to the books, so that it
  is clear which half is slow. One minute for booking lets the Ledger restart once without a loss.
- **99.5% of time** is 3 minutes in 10 hours of running. The stack is one instance of each service
  on one machine, so every restart is an outage.

Correctness has no budget. A duplicate fill, a difference between the Ledger and the Venue, and a
message on the dead-letter topic are wrong even once. The dashboard shows the dead letters. Drift
has no metric: a Reconciliation finds it, or the drift check of a chaos run.

## The window

Budgets count over the **last 14 days**, rolling, because Prometheus keeps 15 days by default. For a
longer window, raise its retention first, and then change `14d` in the rules and on the dashboard.

Only time in which the stack ran counts. The stack is stopped when idle, and Prometheus stops with
it, so a stopped stack neither uses nor earns budget. This also means that a short time of running
makes a small budget: after 10 hours in 14 days, `gateway-availability` allows 3 minutes. Each start of the stack uses a
little of it, because Prometheus is ready before the gateway.

**Error budget left** is 100% when nothing failed, 0% when exactly the allowed share failed, and
negative when the SLO is missed. **Burn rate** is how fast the last hour used the budget: at 1 it
lasts the whole window, and at 10 a tenth of it.

## What the numbers miss

- **A request that got no answer at all.** The gateway counts only what it answered. While it is
  down, `gateway-availability` falls and the other gateway SLOs stand still.
- **How late fills are recorded in the gateway.** It has no objective. `updates behind` on the panel
  **Outbox publish delay, p99** shows it, and new submits are [refused](runbooks/overload.md) while it
  is above 0.25 seconds, which `gateway-requests` counts.
- **A gateway that hangs.** The metrics have a thread of their own, so `up` can be 1 while the
  gateway answers nothing.
- **Outages shorter than a scrape.** Prometheus looks every 5 seconds and the rules run every 15.
- **What happened just before a kill.** Counts since the last scrape are lost with the process. A
  restarted service that passes its old count within 15 seconds hides a part of it too.
- **Booking while Redpanda is down, and for a minute after.** Its metrics are gone, so that time does
  not count. The outage shows in `gateway-publishing` once the events are published.

## When a budget runs low

1. Find the SLO that burns, and when it began, on **Meridian SLOs**.
2. Match the time with **Failures and restarts** on **Meridian services**, and choose a
   [runbook](runbooks/README.md).
3. While a budget is below zero, fix what used it before adding features. That is a rule for the
   Operator, and nothing enforces it.

Chaos runs and load tests use the budget of the stack they run on, on purpose. Before you read a
budget, check whether one of them ran in the window. `deploy/chaos-test.sh` has a stack of its own
and touches no other budget.

## Change a target

Change the `meridian:slo_objective:ratio` rule and the table above; `tests/test_operations_docs.py`
fails while they differ. For another threshold than 50 ms or 1 second, the histogram needs a bucket
at that value (`src/meridian/gateway/_metrics.py`). Restart Prometheus afterwards. The new target
counts for the past 14 days too, but a new threshold only from then on.
