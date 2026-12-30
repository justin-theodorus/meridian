# Load test

Thousands of Bots, each with an Account and an API key of its own, submit market Orders to the
gateway of a running Docker Compose stack. One command holds a rate and reports whether the stack
sustained it. Another searches for the rate at which the 99th percentile of order-to-ack crosses
50 ms. Every Account is routed to the Simulator, and a run refuses to start if one is not, so no
load ever reaches the Binance testnet.

## What is measured

**Order-to-ack** is the time from the moment an Order was due until the gateway saved the Venue's
acceptance of it.

- **It starts** when the schedule says the Order is due, by the generator's clock. That is before it
  is sent, so a late generator, the connection and the wait for the gateway all count.
- **It ends** at `orders.acknowledged_at`, by the gateway database's clock. Postgres stamps it when
  the transaction that saves the acceptance begins. The end of that transaction, usually a few
  milliseconds, is not in it, so the number is slightly too low.

**Refusals.** Under overload the gateway answers a new submit with 503 and `Retry-After`, and saves
nothing ([ADR 0023](../../../docs/adr/0023-a-gate-before-the-app-refuses-submits-under-overload.md)).
A result counts these apart from failures: **Refused/s**, and the time from the send to the refusal.
The generator does not send such an Order again, as a Bot of the SDK would, because its rate is fixed.
**p99 of the acknowledged** leaves the refused Orders out, so it says how the Orders that were taken
fared; the target is still judged on all of them.

An Order that was refused, rejected or never acknowledged counts as infinitely slow. If more than 1%
are, the 99th percentile is "never".

**Fills recorded late** is `fills.recorded_at - filled_at`, for the measured Orders: from the match
in the Simulator until the gateway began to save the fill. Until then positions, Exposure and Daily
loss do not include it, so this says how late the Daily loss limit acts. Order-to-ack does not show
it, because an Order can be acknowledged long before its fill is recorded. The first time is by the
Simulator's clock and the second by the gateway database's. On one machine that is the same clock; on
two, their difference is in the number. The aim is about a second at p99, however long the load lasts.
If the stack did not settle, the fills that were still missing are not in it.

**The schedule never waits.** Orders are due evenly spaced, by one Bot after another, and each is
sent on time however many are still unanswered. A generator that waits for answers sends less just
when the gateway is slow, and leaves the waiting out of its numbers (coordinated omission).

**Two clocks.** On one Linux machine, both read the same clock. Elsewhere the difference is worked
out: the database stamps each Order after it was sent and before it was answered, which leaves a
narrow range over many Orders. The result has the correction and its uncertainty.

Next to it, a result has:

| Number | From | To |
| --- | --- | --- |
| Order-to-ack from send | when the generator really sent the Order | as above |
| Order-to-answer | when the Order was due | the gateway's HTTP answer, when the Order is saved but not yet at its Venue |
| Sent late | when the Order was due | when the generator sent it |
| `gateway_p99_at_most_ms` | the arrival of the request | after the commit of the acceptance, by the gateway's own histogram, as the upper bound of a bucket |

**Who was too slow.** A rate is within the target if at least 99% of it was acknowledged while it was
held and p99 order-to-ack is below 50 ms. If not, the stack missed it, unless the generator sent late
and the latency from the send is below 50 ms. Then the generator was too slow and the step says
nothing about the stack.

## On a fake market, on one machine

```sh
deploy/load-test.sh                               # 50 Bots, 10 Orders per second for 20 seconds
deploy/load-test.sh run --rate 50 --seconds 60
LOAD_TEST_BOTS=200 deploy/load-test.sh knee --seconds 15
```

This starts a stack of its own, provisions the Bots, runs the command and removes the stack with its
volumes. The results stay in `data/loadtest/results/`. They show that the generator works, and say
nothing about the machine the stack is meant for.

## On a stack that is already up

Run this on the machine the stack runs on. It needs Docker, uv and what `uv sync` needs to build the
native module. The generator needs up to 7,500 open files at 500 Orders per second, which
`ulimit -Hn` must allow.

A load test leaves its Accounts, Orders and fills in the stack for good: 10 minutes at 500 Orders per
second are 300,000 Orders. Its Bots also trade in the same book as every other Simulator-routed
Account. So use a stack that has nothing else to do.

1. **Create the User who owns the Bots**, once per stack. The User must have no other Accounts,
   because every Simulator-routed Account the User has becomes a Bot's.

   ```sh
   export MERIDIAN_LOADTEST_PASSWORD=$(openssl rand -hex 16)
   docker compose run --rm -T gateway-cli create-user loadtest --role user \
     <<<"$MERIDIAN_LOADTEST_PASSWORD"
   ```

2. **Provision 2,000 Bots.** Repeating this adds only what is missing, also after it was interrupted.

   ```sh
   uv run python -m meridian.loadtest provision --project meridian --bots 2000
   ```

   The API keys go to `data/loadtest/accounts.json`, which git ignores and only its owner can read.
   `--accounts` names another file. There is one Account more than Bots; see below.

3. **Hold the target rate**, or see where it breaks:

   ```sh
   uv run python -m meridian.loadtest run --project meridian --target "EC2 m7g.xlarge, real market" \
     --rate 500 --seconds 600
   ```

4. **Find the knee.** The rate doubles from `--first-rate` until the stack misses the target, and
   then the range is halved until its ends are within 10%. A rate that was sustained but too slow is
   tried again, and misses the target if two of up to three tries do, because a single disturbance
   would send the search far too low. Every try is in the results:

   ```sh
   uv run python -m meridian.loadtest knee --project meridian --target "EC2 m7g.xlarge, real market" \
     --seconds 60
   ```

`--project` is the Compose project of the stack, and `--target` names the machine and the market in
the results. `--bots` (all), `--warm-up-seconds` (5), `--settle-seconds` (900), `--symbol`,
`--quantity` (0.00001) and `--out` are optional. `MERIDIAN_GATEWAY_URL` is needed only if the gateway
is not reachable where Docker publishes its port.

After each rate the command waits until every Order has ended and every fill is booked, so that no
rate starts with the backlog of the one before. An Order whose send got no answer is canceled.

## What a run checks besides speed

`run` exits with 1 if one of these fails. Being slow is a result and not a failure.

- **Orders.** Every Order a Bot was told of exists, once, in that Bot's Account, and nothing else
  submitted Orders for these Accounts.
- **The submit limit.** The spare Account submits at twice the rate its limit refills, on top of the
  measured rate. It must get HTTP 429, no more of its Orders may be saved than the limit allows, and
  no other Bot may get a 429. If the stack is so overloaded that the spare Account's Orders arrive
  too slowly to reach the limit, the run says that the limit was not tested. Run it again at a rate
  that the stack sustains.
- **Isolation.** About once a second one Bot tries to read another's Account, list its Orders, submit
  to it and cancel one of its Orders. All must get HTTP 404. It also lists its own Orders, which must
  hold none of another's.

These add about 25 requests per second to a `run` with the default limits. `knee` makes none of them
and only checks the Orders.

## Reading the results

Use at least 1,000 Orders per rate. The 99th percentile of 200 is the third slowest of them.

Each run leaves a JSON file, and `report.md` beside it is written again over all of them. The JSON
also has the percentiles of every 10 seconds, the reasons for failed submits and how many CPUs each
service and the generator used.

- **The CPUs are shared.** The generator, both databases, Redpanda and every service run on the same
  CPUs, so a stack with a machine to itself would do better.
- **The gateway is one Python process.** At about 1 CPU in `cpus_used` it cannot go faster, however
  many CPUs are idle.
- **The Bots only submit.** They hold no WebSocket streams, which a Bot of the SDK does, and those
  cost the gateway more work for each Order.
- **Evenly spaced Orders are the easy case.** Real ones come in bursts, which wait longer.
- **A Bot sends every few seconds.** At 500 Orders per second, 2,000 Bots send one each every 4
  seconds, on a connection that stays open. Below about 440 the connection is idle for too long and
  each Order opens a new one, which is in its latency.
- **A submit gives up after 10 seconds** and counts as failed. The gateway may still save and send the
  Order later. This should be rare, because the gateway refuses what it cannot get to within a second.
