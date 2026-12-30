# Too many new Orders

More submits arrive than the gateway can handle, so it refuses some of them with HTTP 503 and
`Retry-After` ([ADR 0023](../adr/0023-a-gate-before-the-app-refuses-submits-under-overload.md)). No
chaos scenario causes this; the [load test](../../src/meridian/loadtest/README.md) does.

## Detection

- **Orders sent by outcome**: `refused for overload` is above 0. This is the one certain sign.
- **HTTP error rate** of `gateway` rises, and `gateway-requests` on **Meridian SLOs** burns, because
  each refusal is a 503.
- **Order-to-ack latency** rises to some hundred milliseconds and stays there.
- `updates behind` under **Outbox publish delay, p99** moves between 0 and some tenths of a second. It
  says how long the oldest fill or other update of a Venue has waited to be recorded. Above 0.25
  seconds the gateway starts no new submit until it has caught up, so more is refused than the
  number of Orders alone explains. **If it keeps rising**, fills are stuck and not just slow: look for
  `Database unavailable; will save again` in the gateway's log and go on with
  [Recovery](#recovery). Without overload it is 0, except for a moment after a restart.
- `docker stats --no-stream` shows the gateway at about 100% of one CPU. If it is well below that, the
  gateway waits for something: see [Recovery](#recovery).

Refusals are not in the log, and they have no trace. The exception is a submit that waited 30 seconds
for the database in vain: it has a trace, and the metrics of requests show it as a 500, although the
client got the 503.

## Impact

- Refused submits saved nothing. A client may repeat them with the same Idempotency key. Bots of the
  SDK do so by themselves, after the time in `Retry-After`, and stop after a minute without success.
- The Orders that were taken are sent and booked as usual, only later.
- Cancels, Kill switches and the dashboard keep working, but are slower.
- Fills are recorded within about a second, because new submits wait for them. Until then positions,
  Exposure and Daily loss do not include them. The [load test](../../src/meridian/loadtest/README.md)
  reports how late they were.
- The books are right.

## Recovery

1. **Find out whether the gateway is busy or stuck.** With its CPU full, there are too many Orders:
   go on with step 2. Otherwise its database is slow or away, and submits pile up behind it. Then
   follow [drop-network](drop-network.md) or [delay-network](delay-network.md).
2. **Find who sends the most**, and stop those Bots, or engage the Kill switch of their Account:

   ```sh
   docker compose exec gateway-db psql -U gateway_owner -d gateway -c "
     SELECT account_id, count(*) FROM orders
     WHERE created_at > now() - interval '1 minute' GROUP BY account_id ORDER BY count DESC LIMIT 10"
   ```

   This counts the Orders that were taken. An Account whose submits are all refused does not show.
3. If many Accounts share the load, lower `GATEWAY_SUBMIT_LIMIT` in `.env`, the Orders one Account may
   send at once, and start the gateway again. Read
   [Orders without an answer](README.md#orders-without-an-answer) first.
4. **Do not restart the gateway** to get rid of the load. The clients come back with it.
5. Nothing has to be repaired. The gateway is back to normal within seconds after the load ends.
