# The Ledger dies

Scenario `kill-ledger`: `kill -9` of the Ledger's consumer, the service `ledger`. The Ledger's API,
`ledger-api`, is another service and goes on.

## Detection

- **Services**: `ledger` is Down.
- **Consumer lag** rises with every fill and does not come down. It is measured at the bus, so it
  also works while the Ledger is down. In a quiet market it stays at a small number, such as 1.
- After a minute with an event waiting, `ledger-booking` on **Meridian SLOs** starts to burn.
- `docker compose ps -a ledger` says `Exited (137)`. If it restarts again and again instead, `restart
  ledger` keeps rising under **Failures and restarts**.

## Impact

- Trading goes on. Risk limits do not depend on the Ledger, because the gateway keeps its own
  Exposure.
- **Balances and positions are stale, and nothing says so**: the API answers 200 with the books as
  they were. In `GET /v1/accounts/<Account ID>/positions`, `quantity` falls behind
  `exposure.position_quantity`.
- A Reconciliation can find differences that are only late bookings.
- Nothing is lost. The events wait on the bus, which keeps them forever.

## Recovery

1. Start it: `docker compose start ledger`.
2. Wait. The bus holds the events back until the dead consumer's session has expired, 10 seconds
   after its last sign of life. In the check, a fill was booked about 10 seconds after a `kill -9`
   with an immediate restart, and about 1 second after the start when the Ledger had been down for
   longer than that.
3. **Do not restart it again while it waits.** Each `kill -9` adds another dead session: two or three
   in a row took between 10 and 23 seconds. If you have to restart a running Ledger, use `docker compose
   restart ledger`, which signs it off first and took about 2 seconds.
4. If **Consumer lag** is not falling after a minute, look at the group and the log:

   ```sh
   docker compose exec redpanda rpk group describe ledger
   docker compose logs --tail 100 ledger
   ```

   More `MEMBERS` than 1 are dead sessions that have not expired yet. An exception that repeats
   means that the Ledger stops on every try. It names the cause, most likely its
   [database or the bus](drop-network.md). An event that can never be booked does not cause this: it
   goes to the dead-letter topic.
5. [Check the books](README.md#check-the-books-afterwards). `skipped the redelivered event` in the
   log is normal: an event came twice and was booked once.
