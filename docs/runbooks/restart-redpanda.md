# Redpanda restarts or is away

Scenario `restart-redpanda`: the event bus restarts while Orders are under way.

## Detection

- **Services**: `redpanda` is Down. A restart of a few seconds may not show.
- **Consumer lag** has no data, because the number comes from Redpanda. It does not rise, so do not
  read a missing line as zero.
- `outbox relay` under **Failures and restarts** rises by 1 for about every 30 seconds of outage in
  which something was to be published. A short restart does not raise it.
- After the outage, **Outbox publish delay, p99** jumps to its length, and `gateway-publishing` on
  **Meridian SLOs** falls. `ledger-booking` does not count the time in which Redpanda is down.
- The logs of the gateway, the relay, the Ledger and the Simulator are full of connection errors
  from `rdkafka`, and the Simulator's of `A tick of BTCUSDT was lost`.

## Impact

- **Orders are still accepted, sent and filled.** Neither the gateway nor the Simulator needs the bus
  for that.
- Fills are not booked, so balances and positions are stale. Events wait in the gateway's outbox.
- There are no ticks. The gateway keeps the last Mid, so open positions and Daily loss are valued at
  an old price. The market data on the dashboard stands still. Bots refuse to submit after 5 seconds
  without a change of the market.
- A gateway that starts meanwhile waits 5 seconds for ticks and then takes Orders without a Mid.
- Nothing is lost except ticks.

## Recovery

1. Look at it: `docker compose ps -a redpanda` and `docker compose logs --tail 50 redpanda`. A full
   disk is a likely cause, because the topics with Orders and fills are kept forever: `df -h`.
2. Start it: `docker compose start redpanda`, or `docker compose restart redpanda` if it runs but
   does not answer.
3. Wait until `docker compose ps redpanda` says `healthy`. The relay, the Ledger, the gateway and the
   Simulator connect again by themselves. In the check, the outbox was empty about a second after
   the start. Do not restart the others.
4. If the outbox does not empty, count what waits, and look at the relay:

   ```sh
   docker compose exec gateway-db psql -U gateway_owner -d gateway -c \
     "SELECT count(*), min(created_at) FROM outbox WHERE published_at IS NULL"
   docker compose logs --tail 50 gateway-relay
   ```

5. If the outbox is empty but **Consumer lag** stays above 0, go on with
   [kill-ledger](kill-ledger.md#recovery).
6. [Check the books](README.md#check-the-books-afterwards).

**Never remove the volume `redpanda`** to get it going. Events that were published but not booked yet
exist only there as far as the relay knows: it does not publish them again. Never change the number
of partitions either, because that breaks the order of an Account's events.
