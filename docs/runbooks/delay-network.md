# Every connection is slow

Scenario `delay-network`: about 50 ms more each way on every connection that goes through Toxiproxy,
for 15 seconds. The link between the gateway and the Simulator is not one of them (ADR 0021).

## Detection

Nothing is Down, nothing restarts, and there are few or no errors. Instead, several panels rise at
the same moment:

- **Order-to-ack latency**: in the check, the panel's p99 went from under 50 ms to between 8 and 10 seconds. The
  delay counts many times, because one Order needs several statements in the database one after
  another, and Orders of the same Account wait for each other.
- **Gateway request latency, p99** for `POST /v1/accounts/{account_id}/orders`: up to about 9 seconds.
- **Event processing, p99** and **Outbox publish delay, p99**: up to about 5 and 2 seconds.
  The panels estimate these from coarse buckets, and **Event processing, p99** cannot show more than 5.
- **Consumer lag** rises a little and comes down again.
- `gateway-latency` and `gateway-publishing` on **Meridian SLOs** burn.

If only one of these rises, a single link or service is slow, not the network. Which one:

| Only this rises | Look at |
| --- | --- |
| Order-to-ack of one Venue | That Venue, or the way to it |
| Gateway request latency, on every route | `gateway-db` |
| Event processing | `ledger-db` |
| Outbox publish delay | Redpanda, or the relay |

The dashboard **Meridian Orders** opens the trace of one Order, which shows the step that took the
time.

## Impact

- Orders arrive at the Venue late, so market Orders fill at a later price.
- Fewer Orders fit through, because each holds locks and one of the gateway's few database
  connections for longer. Above that rate the gateway [refuses new submits](overload.md).
- A send that takes longer than 10 seconds counts as
  [without an answer](README.md#orders-without-an-answer), and then the delay has become an outage.
- Cancels and Kill switches are late as well.
- The books are right, but late.

## Recovery

1. See whether the machine itself is the cause, which looks the same: `docker stats --no-stream`, and
   `free -h` and `df -h` on the stack instance.
2. If Toxiproxy is in the stack, remove its faults: `docker compose restart toxiproxy`. Take it out
   of a stack that needs no chaos runs: `docker compose up --detach --remove-orphans` without
   `deploy/chaos.compose.yaml`.
3. If it lasts, reduce the load: stop Bots first. If late fills are a risk, engage the Kill switch.
   Expect it to be slow too.
4. **Do not restart services.** None of them is broken, and a restart of the gateway adds its own
   outage. All of them caught up by themselves in the check.
5. Look for [Orders without an answer](README.md#orders-without-an-answer) if `unknown` rose in
   **Orders sent by outcome**.
6. [Check the books](README.md#check-the-books-afterwards).
