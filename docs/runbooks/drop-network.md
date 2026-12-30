# A connection loses its traffic

Scenario `drop-network`: on one connection after another, everything sent one way disappears for 5
seconds. The connection stays open, so both sides wait instead of failing. The harness does this with
Toxiproxy on the Bots' way to the gateway, on the links to both databases and to Redpanda, and on the
two links to the fake testnet.

## Detection

**Everything can stay Up and `healthy`**, because neither the metrics nor the health checks use the
broken link. Look for what stands still:

| The broken link | What shows it |
| --- | --- |
| Client to gateway | Clients time out, while the gateway's panels look normal, with fewer requests |
| Gateway to `gateway-db` | Every request hangs, except most new submits, which are refused with 503 within a second: `refused for overload` rises under **Orders sent by outcome**. The others are counted only when they end, so **Gateway request latency, p99** has no data at first and then jumps to the length of the outage, with 500s in **HTTP error rate**. `outbox relay` rises, because the relay uses the same database |
| Ledger to `ledger-db` | **Consumer lag** rises while `ledger` is Up. Once the link is back, `restart ledger` rises by 1, because the Ledger stops when it loses its database and Docker starts it again |
| Relay or Ledger to Redpanda | **Outbox publish delay, p99** jumps after the outage. The Ledger's log says `Consumer group session timed out`. If only the Ledger's link is broken, **Consumer lag** rises |
| Gateway to the testnet | **Orders sent by outcome**: `unknown binance_testnet` rises. The log says `The Binance testnet is unreachable`. For the stream alone, `binance_testnet stream` rises under **Failures and restarts** |

To test a link from inside a service, in this example from the gateway to its database. `ok` means
that the port takes a connection:

```sh
docker compose exec gateway python -c "
import socket; socket.create_connection(('gateway-db', 5432), 3); print('ok')"
```

The ports are `gateway-db` and `ledger-db` 5432, `redpanda` 9092, `simulator` 8100 and `ledger-api`
8200. With Toxiproxy in the stack this goes around it, so it tests the network and not the proxy.

## Impact

- **Client to gateway**: a submit may have become an Order although the client got no answer. The
  client must repeat it with the same Idempotency key.
- **Gateway to `gateway-db`**: nobody can submit, cancel, or engage a Kill switch, and open Orders can
  still fill at the Venue. The gateway saves those fills when the database is back. A submit or a
  cancel that got an error may have been saved all the same. The gateway then finishes it once the
  database is back, so **an Order can be placed after its submit got an error**, late if the outage
  was long. A market Order that is 10 seconds old by then is canceled instead. If a client no longer
  wants a limit Order, it must look for the Order and cancel it.
- **Ledger to `ledger-db`**, or **to Redpanda**: as when the [Ledger dies](kill-ledger.md#impact).
- **Relay to Redpanda**: as when [Redpanda is away](restart-redpanda.md#impact), but ticks go on.
- **Gateway to the testnet**: Orders of Accounts on the testnet stay in PENDING_SEND, and their
  cancels fail until the link is back. The Simulator is not affected.

## Recovery

1. Find the link with the table, and repair the network. If Toxiproxy is in the stack, it may be the
   cause, for example after a chaos run that was killed: `docker compose restart toxiproxy` removes
   every fault it holds.
2. All services connect again by themselves once the link is back. In the check, new Orders filled
   within a few seconds.
3. If one does not, its old connection may still wait for an answer that was lost. Restart only that
   service. `gateway-relay` and `ledger` can be restarted at any time. Before you restart the
   gateway, read [Orders without an answer](README.md#orders-without-an-answer), because it then
   sends old limit Orders again.
4. If the link to the Simulator was the broken one, treat it as a
   [frozen Simulator](freeze-simulator.md#recovery): a submit may still arrive late. The harness
   never breaks this link with a proxy (ADR 0021).
5. Deal with the [Orders without an answer](README.md#orders-without-an-answer). The gateway repeats
   cancels that failed by itself.
6. [Check the books](README.md#check-the-books-afterwards).
