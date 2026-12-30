# The gateway dies

Scenario `kill-gateway`: `kill -9` of the gateway while Orders are under way. The same steps fit a
crash, or a gateway that hangs and has to be killed.

## Detection

- **Services**: `gateway` is Down. An outage of a few seconds can fall between two scrapes; then only
  `restart gateway` under **Failures and restarts** rises.
- Clients cannot connect, and the dashboard does not load.
- `docker compose ps -a gateway` says `Exited (137)` after a `kill -9` or when memory ran out.
- On **Meridian SLOs**, `gateway-availability` falls. The other gateway SLOs stand still, because
  nobody counts requests that found no gateway.

## Impact

- Nobody can submit, cancel, or engage a Kill switch. **Open Orders stay open at the Venue and can
  fill meanwhile.**
- Saved Orders are safe. One that was saved but not acknowledged stays in PENDING_SEND.
- A client that got no answer does not know whether its Order exists. It must repeat the submit with
  the same Idempotency key, which never makes a second Order. Bots do so by themselves for a minute
  and then end with an error.
- The relay and the Ledger go on, so what was already in the outbox is still booked.

## Recovery

1. Make sure that no other gateway runs on this database, also none outside this Compose project:
   look for one in `docker ps`.
2. Save what it said last, and read it later: `docker compose logs --tail 500 gateway > gateway.log`.
   Until the gateway is back, nothing can cancel open Orders.
3. Start it: `docker compose start gateway`. It took about 3 seconds until it was healthy.
4. Do nothing about the interrupted sends. The new gateway looks each one up at its Venue. If the
   Venue has it, the gateway records that. If not, it sends the Order again, and the log says
   `does not have it; sending it again`. An Order whose cancel was requested, or whose Account is
   under a Kill switch, ends as CANCELED instead. So does a market Order that is 10 seconds old or
   older, with the reason `market Order too old to send`. On the testnet that is every interrupted
   market Order. Submit it anew if it is still wanted.

   **This also sends old limit Orders** that waited in PENDING_SEND since before the crash. If you do not
   want those, engage the Kill switch as soon as the gateway answers. That does not stop what was
   already sent, because the lookups begin at once.

   Nor do anything about cancels. The new gateway passes on those that the old one had saved, and
   repeats them until their Orders end.
5. For the testnet, a line `its lookup failed; will look it up again` right after the start is normal.
   The gateway believes only 16 seconds after its start that the testnet never got an Order, and one
   try lasts only 10.
6. Start the Bots again that ended with an error.
7. [Check the books](README.md#check-the-books-afterwards).

If an interrupted Order ends REJECTED, the Simulator was still warming up when it was sent again.
Submit it anew if it is still wanted.
