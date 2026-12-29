# Toxiproxy stays off the link between the gateway and the Simulator

The chaos harness (`meridian.chaos`) drops and delays connections with Toxiproxy. It sits on the Bots' way to the gateway and on the links to both databases, to Redpanda and to the fake testnet, but never between the gateway and the live Simulator. That link is broken by freezing the Simulator with `docker pause` and killing the gateway instead.

ADR 0011 relies on a restart ending every open connection: after a "not found" lookup, an earlier submit must not reach the Simulator any more, and the fence against it is lost when the Simulator restarts. We tried Toxiproxy 2.13.0 with both sides dying:

- **On a link that is already made it is safe.** When the upstream dies, Toxiproxy closes the client's connection, and it never connects an existing link again. A new upstream gets nothing of the old one's.
- **While a link is being made it is not.** Toxiproxy accepts the client first and only then connects to the upstream. The client sees an open connection, sends its request and may die. We froze an upstream with a full backlog, let a client send a request and killed it, then killed the upstream and started another in its place. The new one received the dead client's request.

So a submit of a killed gateway could reach a Simulator that has restarted since and no longer knows that the Order was looked up. The Order would be placed although its lookup said "not found", which is the duplicate that ADR 0011 rules out. The product has no such proxy, so a failure found that way would not be one of the product.

`docker pause` keeps the connections end to end and the Simulator's process the same. The submits of the killed gateway wait in the kernel in front of the frozen Simulator and reach it together with the new gateway's lookups, which is the race the fence exists for.

The databases are not exposed to this: a client must get several answers from Postgres before it can send its first statement, and a dead one never does. Bots and the relay repeat what had no answer with the same Idempotency key or event ID. The fake testnet's own guard is time, not connections: a lookup says "not found" only 16 seconds after the last possible send, by when the testnet refuses a late one by its timestamp.

The link to the real testnet is not cut, because the gateway has no setting for the testnet's address, on purpose. There the scenarios that kill services and restart Redpanda apply, and `drop-network` and `delay-network` act on the links within the stack.
