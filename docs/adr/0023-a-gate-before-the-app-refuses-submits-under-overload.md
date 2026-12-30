# A gate before the app refuses submits under overload

With far more new Orders than it can handle, the gateway confirmed almost none. Every submit waited up to 30 seconds for one of the four database connections, while its sender gave up after 10. So the gateway worked on requests nobody waited for, and the fills and acknowledgements of the Orders it did take waited in the same line. Now `SubmitGate` in `gateway/_submit_gate.py`, the outermost middleware, lets 2 submits be worked on at once and 16 wait for at most a second. It answers the rest at once with 503 and `Retry-After: 1`.

- **Only new submits are bounded.** They hold at most two of the four connections, and the pool serves waiters in order, so fills, acknowledgements, cancels, Kill switches and send recovery always get through. When these wait for a connection, the submits wait among them in the pool and keep their turns, which slows new submits down by itself.
- **The number waiting is bounded, not only their time.** At the capacity of the measured stack, about 63 Orders a second, 16 waiting submits are a quarter of a second. A longer line only makes Orders late, and a shorter one refuses a burst of a dozen Orders on an idle gateway. A larger burst is refused in part, also when its Account may send that many at once (`GATEWAY_SUBMIT_LIMIT`).
- **It decides before anything else.** The API key is not checked, no trace is started and the gateway writes no access log, because at hundreds a second the refusals alone would fill the gateway's one CPU. The price is that a caller without a valid key takes turns too. A flood of such requests used to delay the submits of others, and now it gets some of them refused. The gateway is not meant for the open internet.
- **A turn ends when the answer starts.** The send to the Venue comes afterwards and takes no turn. If it did, one Venue that hangs would block the submits to the other.

A refusal comes before the first statement of the submit, so it saved nothing, and its Idempotency key can be used again. That also holds for a submit that has its turn but gets no connection from the pool within the pool's 30 seconds. Every other database error stays a 500, because the Order may have been saved. A refusal speaks for its own request only: if an earlier try with the same key got no answer, there may still be an Order, and only a repeat finds out.

**503 and not 429**, because 429 already says that this Account sends too fast, which its owner can change. Overload is not the caller's fault. Other 503s, such as no Simulator connected, have no `Retry-After`, and that is how a client tells them apart.

We rejected:

- **A shorter timeout or `max_waiting` on the connection pool.** The pool does not know who asks, so it would refuse fills and cancels as well, and only after the work of parsing the request.
- **Uvicorn's `limit_concurrency`.** It would refuse cancels and health checks too.
- **More connections.** The gateway's CPU is full, not Postgres.

## Fills come before new submits

One loop per Venue saves its updates one after another, on the same full CPU. With the gate as above, ten minutes at 500 Orders a second on the stack's machine left fills up to 134 seconds late, and until then positions, Exposure and Daily loss lacked them. So the gate also asks how long the oldest update that is not saved yet has been waiting. While that is more than 0.25 seconds at any Venue, no new submit is started. Those that have a turn or wait for one stay in line, for the same second at most.

- **This can lower the number of confirmed Orders**, to what the gateway can also record the fills of. The higher number before was partly borrowed: it was paid back after the load.
- **It does not swing**, because the line of waiting submits starts again the moment the loop has caught up, and the bound is short. A bound of 0.5 seconds made fills later and confirmed no more Orders.
- **The wait is measured with the gateway's own clock**, never by comparing a fill's time with it, which would count a Venue's clock and every old fill that is read again. An update of the testnet waits from its arrival. One of the Simulator may have come at any moment since the answer before the one that brought it, so the time spent on that answer's updates is added.
- **A Venue that is slow or away does not stop the submits to the other.** It delivers no updates, so none wait. For the same reason the loop never waits for an answer of a Venue: a cancel that a late acceptance calls for is sent beside it.

We measured before we chose this over saving updates in batches. An update takes about 1 ms when nothing else runs and about 10 ms under load, because each of its 15 round trips to the database waits for its next turn on the full CPU. The updates themselves are only about 8% of the gateway's work, so making them cheaper would hardly help, and with thousands of Accounts nearly every update of a batch belongs to another one, which row-level security keeps in a transaction of its own (ADR 0010).

The price is that the bound is shared, because the CPU is. Many updates that arrive at once hold up every Account's submits until they are recorded, at either Venue. That happens when the testnet's stream of an Account with many open Orders connects again and its fills are looked up, and when the gateway reads many of the Simulator's updates again (ADR 0011). One update that cannot be saved because the database fails does the same. When a Simulator's backlog is longer than one batch of about 1,000 updates, the measured wait is shorter than the real one, but still far above the bound.

A database that hangs now stops new submits once two of them wait for it, where it took four before. All of them fail then either way, but all except those two now fail within a second instead of 30. Two turns also leave a little throughput unused at times. We measured 2 or 3 turns and 8 or 16 waiting under load, and the differences were smaller than the noise.
