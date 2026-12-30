# Runbooks

What to do when a part of the stack breaks: one runbook for each scenario of the
[chaos harness](../../src/meridian/chaos/README.md), and one for overload. Each says how to detect the fault, what it does
to Users and the books, and how to recover. [slos.md](../slos.md) has the SLOs they refer to.

| Runbook | The fault |
| --- | --- |
| [kill-gateway](kill-gateway.md) | The gateway dies while Orders are under way |
| [kill-ledger](kill-ledger.md) | The Ledger's consumer dies, so fills are not booked |
| [kill-simulator](kill-simulator.md) | The live Simulator dies |
| [freeze-simulator](freeze-simulator.md) | The Simulator hangs, and the gateway is replaced meanwhile |
| [restart-redpanda](restart-redpanda.md) | The event bus restarts or is away |
| [drop-network](drop-network.md) | A connection between two services loses its traffic without closing |
| [delay-network](delay-network.md) | Every connection is slow |
| [overload](overload.md) | More new Orders arrive than the gateway can handle |

The steps were checked on a stack with a fake market and a fake testnet, on a laptop, by running each
scenario and by holding most of the faults for longer than the harness does. For overload, the signs
and the return to normal were checked with the load test, but not its recovery steps. Times in the runbooks
come from there, so expect others elsewhere.

All commands run in the directory of `compose.yaml` on the machine the stack runs on; on the
[stack instance](../../deploy/aws/README.md#the-stack-instance) that is `/opt/meridian`. Panel names
are those of the Grafana dashboard **Meridian services** unless another one is named.

## Find the runbook

Look at **Services** first, then at the panels below it. Prometheus looks every 5 seconds, so a
shorter outage can leave no `Down` at all; **Failures and restarts** still shows the restart.

| What you see | Runbook |
| --- | --- |
| `gateway` is Down | [kill-gateway](kill-gateway.md) |
| `ledger` is Down, or **Consumer lag** stays above 0 with everything Up | [kill-ledger](kill-ledger.md) |
| `simulator` is Down and `docker compose ps -a` says `Exited` | [kill-simulator](kill-simulator.md) |
| `simulator` is Down although its container runs, or it is Up but `unknown simulator` rises under **Orders sent by outcome** | [freeze-simulator](freeze-simulator.md) |
| `redpanda` is Down, and **Consumer lag** has no data | [restart-redpanda](restart-redpanda.md) |
| Everything is Up, but requests get no answer, or one kind of work stands still | [drop-network](drop-network.md) |
| `simulator stream` rises, and the gateway's log says `the cursor is` of another Tape or past its end | [The Simulator's Tape does not match](#the-simulators-tape-does-not-match) |
| Everything is Up and works, but every latency rose at once | [delay-network](delay-network.md) |
| `refused for overload` is above 0 under **Orders sent by outcome** | [overload](overload.md) |

`recorder` shows only if Prometheus was told of one. It runs on an instance of its own, so it can be
Down without a fault in the stack.

A crash and a `docker kill` differ: Docker restarts a service that crashed, but not one that was
stopped or killed by hand. That one stays `Exited` until you start it.

## Orders without an answer

A send that gets no answer from the Venue leaves its Order in PENDING_SEND, because nobody knows
whether the Venue has it. The panel **Orders sent by outcome** counts these as `unknown`.

**A running gateway does not look such an Order up again by itself**, with the exception of the
testnet's stream below. What happens next depends on the Venue:

- The Venue has it and reports something about it, such as a fill. The Order then moves on.
- The Venue has it and it rests there without a fill. On the Simulator it stays in PENDING_SEND,
  although it can fill at any time. The testnet reports the acceptance, which ends the doubt.
- The testnet's stream of the Account connects again. The gateway then looks up the Account's open
  Orders and records those the testnet has, but it does not send the others again.
- The Venue never got it. It stays in PENDING_SEND until a cancel, a Kill switch or a restart of the
  gateway.

An Order in PENDING_CANCEL is different: a running gateway goes on with its cancel by itself.

Until then it counts toward the Account's Exposure. List them all:

```sh
docker compose exec gateway-db psql -U gateway_owner -d gateway -c "
  SELECT account_id, id, created_at, symbol, side, type, status, filled_quantity,
    acknowledged_at IS NOT NULL AS is_at_venue
  FROM orders WHERE status IN ('PENDING_SEND', 'PENDING_CANCEL') ORDER BY created_at"
```

One in PENDING_CANCEL with `is_at_venue` true was accepted, and only its cancel is not through yet.
The gateway repeats it, after 5 seconds at first and then up to every 30, also after a restart. If it
stays there, look in the log for `no longer repeating the cancel`: the Venue said three times that no
such Order is open, but has not reported how it ended. While the testnet's stream is broken that is
normal, and the report comes once the stream is back. Otherwise a restart of the gateway, or another
cancel, asks again. If that does not end it, compare the Order with the Venue by hand.

This is about answers of the Venue. If instead the gateway's *database* was lost while it saved a
submit or a cancel, the client got an error, but the gateway finds out by itself what was saved once
the database is back. It then looks a saved Order up at the Venue and sends it, unless it is a market
Order that is too old by then, and goes on until the Venue answers, or passes the saved cancel on.
A cancel of an Order that it is still looking into does not have to be repeated. Its log says `A commit failed; will find out whether it went through`.

An Order that is only seconds old may just be on its way. Once the Venue answers again, end the
others in one of three ways:

| Way | What it does to an Order the Venue never got | Use it when |
| --- | --- | --- |
| Cancel the Order | Looks it up at the Venue and ends it as CANCELED | There are a few |
| Engage the Account's Kill switch in the dashboard's header, and release it afterwards | The same for every open Order of the Account, also those that are fine | The Account's Orders may all go |
| Restart the gateway | **Sends a limit Order again**, however old it is. Ends a market Order as CANCELED if it is 10 seconds old or older | The limit Orders are still wanted |

A cancel, with an API key of the Account or a session:

```sh
curl -X DELETE -H "Authorization: Bearer $API_KEY" \
  "http://127.0.0.1:8000/v1/accounts/$ACCOUNT_ID/orders/$ORDER_ID"
```

If the Venue already has the Order, a cancel or a Kill switch cancels it there, and a restart only
records that it was accepted. A cancel that fails because the Venue is away leaves the Order in
PENDING_CANCEL until the Venue is back, and the gateway repeats it. That includes the cancels of a
Kill switch that was released meanwhile.

So **cancel the limit Orders that are no longer wanted before you restart the gateway**. A market Order
has no price to protect it, so an old one is not sent: it ends with the reason
`market Order too old to send`. On the testnet that is every market Order whose send was interrupted,
because the gateway can only be sure after 16 seconds that the testnet never got it.

## The Simulator's Tape does not match

The gateway's log says every second `the cursor is of another Tape` or `the cursor is past the end of
this Tape`, and `simulator stream` rises under **Failures and restarts**. The volumes `gateway-db` and
`simulator` are of different moments: one was removed, replaced or restored without the other. The
gateway then records no fills of the Simulator, although it goes on sending Orders there. The testnet
is not affected.

1. Engage the global Kill switch, so that nothing more trades on the Simulator.
2. **Put both volumes back from the same moment**, and start both services. The gateway goes on by
   itself. If `gateway-db` is the older one of a pair with the same Tape, there is no such error: the
   gateway reads the updates since then again.
3. If there is no such copy and the stack holds nothing worth keeping, remove both volumes and the
   Ledger's, and start anew.
4. If the gateway's data has to stay and its old Tape is lost, make it read the new Tape from the
   start:

   ```sh
   docker compose stop gateway simulator
   docker compose exec gateway-db psql -U gateway_owner -d gateway -c \
     "DELETE FROM venue_cursors WHERE venue = 'simulator'"
   docker compose start simulator gateway
   ```

   **This can lose fills.** The new Tape repeats fill IDs of the old one, and the gateway drops such a
   fill. Its log then says `Fill dropped, its ID belongs to another Order's fill`. Orders that were
   open on the old Tape never end there.

An older copy of the same Tape is not noticed once it has grown past where the gateway was. That is
one more reason never to restore only one of the two.

## Check the books afterwards

After every incident, once **Consumer lag** is back at 0:

1. **Dead letters** has not grown. If it has, the books miss an event, and there is no tool yet that
   repairs them.
2. Nothing is left in the outbox. This prints 0:

   ```sh
   docker compose exec gateway-db psql -U gateway_owner -d gateway -qtAc \
     "SELECT count(*) FROM outbox WHERE published_at IS NULL"
   ```

3. For an Account on the testnet, start a Reconciliation on the dashboard. It must find no
   differences.
4. Reconciliation does not serve Accounts on the Simulator. For those, compare the Ledger's position
   with the gateway's: `GET /v1/accounts/<Account ID>/positions` returns `quantity` from the Ledger
   and `exposure.position_quantity` from the gateway, and they must be equal. The harness compares
   more, but only for Accounts that nothing else trades on.
5. No Order is left [without an answer](#orders-without-an-answer).

## Rules that hold in every incident

- **Run one gateway per database.** Stop the old one before starting its replacement, or its sends
  under way look interrupted and can be placed twice.
- **Keep the volumes `gateway-db` and `simulator` together.** Remove or restore both or neither. A
  new Simulator gives out fill IDs that the gateway already has, and the gateway would drop the new
  fills as repeats. If they no longer match, see [below](#the-simulators-tape-does-not-match).
- **Never `docker compose down --volumes`** to repair something. It deletes the books and the Tape.
- **Restart the Ledger and the relay whenever you like.** Both go on where they were, and events that
  come twice are booked once.
