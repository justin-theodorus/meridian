# The Simulator hangs

Scenario `freeze-simulator`: the live Simulator is frozen, so its connections stay open and nothing
answers. The gateway whose submits wait in front of it is killed and replaced, and then the
Simulator goes on. This is the hardest case for placing each Order once, because old submits and the
new gateway's lookups arrive together (ADR 0011).

## Detection

- `docker compose ps simulator` says `Up ... (Paused)` if the container is paused, and **Services**
  shows `simulator` as Down. If only the process hangs, `docker compose ps` says `(unhealthy)` after a
  while, but **Services** can go on showing Up, because the metrics have a thread of their own. Then
  go by the next point.
- **Orders sent by outcome**: `unknown simulator` rises, but only 10 seconds after each submit, which
  is how long the gateway waits for an answer. When the Simulator is dead instead, it rises at once.
- The gateway's log says `the outcome of its send is unknown` with a `TimeoutError`.
- `simulator stream` under **Failures and restarts** rises late, after up to 30 seconds, because the
  gateway's request for updates waits that long. If the Simulator's queue of new connections is full,
  it rises about every 3 seconds instead.

The harness freezes it for so short a time that none of this may show. A `sending it again` in the
log of the new gateway is then the only trace.

## Impact

As when the [Simulator dies](kill-simulator.md#impact), with one difference: **an Order that got no
answer may still be placed.** Its submit waits in front of the Simulator and is read once that goes
on. In the check, a market Order submitted during a freeze of 20 seconds filled after it. A limit
Order was placed too, and still showed PENDING_SEND.

## Recovery

1. If the container is paused, let it go on: `docker compose unpause simulator`. Otherwise restart
   it: `docker compose kill simulator`, then `docker compose start simulator`. A restart ends every
   open connection, so submits that still wait there are lost and their Orders are not placed. That
   is safe: the gateway still has them as unanswered.
2. **Do not restart the gateway to get rid of the errors.** It would not help, and it sends every
   limit Order again that the Simulator does not have. If the gateway died as well, start it as in
   [kill-gateway](kill-gateway.md). The order does not matter: an Order that both an old submit and
   the new gateway try to place is placed once.
3. Wait until `docker compose ps simulator` says `healthy` and new Orders are accepted.
4. Deal with the [Orders without an answer](README.md#orders-without-an-answer). Do not assume that
   they were never placed. A cancel looks each one up first.
5. [Check the books](README.md#check-the-books-afterwards).
