# A gate before the app refuses submits under overload

With far more new Orders than it can handle, the gateway confirmed almost none. Every submit waited up to 30 seconds for one of the four database connections, while its sender gave up after 10. So the gateway worked on requests nobody waited for, and the fills and acknowledgements of the Orders it did take waited in the same line. Now `SubmitGate` in `gateway/_submit_gate.py`, the outermost middleware, lets 2 submits be worked on at once and 16 wait for at most a second. It answers the rest at once with 503 and `Retry-After: 1`.

- **Only new submits are bounded.** They hold at most two of the four connections, and the pool serves waiters in order, so fills, acknowledgements, cancels, Kill switches and send recovery always get through. When these fall behind, the submits wait among them in the pool and keep their turns, which slows new submits down by itself.
- **The number waiting is bounded, not only their time.** At the capacity of the measured stack, about 63 Orders a second, 16 waiting submits are a quarter of a second. A longer line only makes Orders late, and a shorter one refuses a burst of a dozen Orders on an idle gateway. A larger burst is refused in part, also when its Account may send that many at once (`GATEWAY_SUBMIT_LIMIT`).
- **It decides before anything else.** The API key is not checked, no trace is started and the gateway writes no access log, because at hundreds a second the refusals alone would fill the gateway's one CPU. The price is that a caller without a valid key takes turns too. A flood of such requests used to delay the submits of others, and now it gets some of them refused. The gateway is not meant for the open internet.
- **A turn ends when the answer starts.** The send to the Venue comes afterwards and takes no turn. If it did, one Venue that hangs would block the submits to the other.

A refusal comes before the first statement of the submit, so it saved nothing, and its Idempotency key can be used again. That also holds for a submit that has its turn but gets no connection from the pool within the pool's 30 seconds. Every other database error stays a 500, because the Order may have been saved. A refusal speaks for its own request only: if an earlier try with the same key got no answer, there may still be an Order, and only a repeat finds out.

**503 and not 429**, because 429 already says that this Account sends too fast, which its owner can change. Overload is not the caller's fault. Other 503s, such as no Simulator connected, have no `Retry-After`, and that is how a client tells them apart.

We rejected:

- **A shorter timeout or `max_waiting` on the connection pool.** The pool does not know who asks, so it would refuse fills and cancels as well, and only after the work of parsing the request.
- **Uvicorn's `limit_concurrency`.** It would refuse cancels and health checks too.
- **More connections.** The gateway's CPU is full, not Postgres.

**Fills still fall behind.** They get their connection, but one loop saves them one after another on the same full CPU. On the stack's machine, ten minutes at 500 Orders a second left them up to 134 seconds late, while up to 75 a second they were on time. The gate looks only at submits and does not notice.

A database that hangs now stops new submits once two of them wait for it, where it took four before. All of them fail then either way, but all except those two now fail within a second instead of 30. Two turns also leave a little throughput unused at times. We measured 2 or 3 turns and 8 or 16 waiting under load, and the differences were smaller than the noise.
