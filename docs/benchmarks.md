# Benchmarks

Every number that Meridian claims, how it was measured and what it does not show.

All numbers live in [`benchmarks/results.json`](benchmarks/results.json). To change one, edit it there
and run `uv run python -m meridian.benchmarks`, which updates this page, the README, the design doc
and the charts. A test fails while they differ. A `null` in the file means not measured yet;
[`_results.py`](../src/meridian/benchmarks/_results.py) says which fields each result has.

<!-- claims.pending -->

Still to come:

- the recorder's coverage over 7 days
- a Backtest over those 7 days

<!-- /claims.pending -->

**Words used here.** An **Order** is an instruction to buy or sell, and a **fill** is a trade it leads
to. **p50** is the time half of the measurements stay under, and **p99** the time 99 of 100 stay
under. A **market record** is one change that Binance published: a trade, or new sizes at some prices.
The **Tape** is the file of all of them.

## Machines

**The laptop** runs the engine, the Backtests and the crash loop:

<!-- laptop -->

|  |  |
| --- | --- |
| CPU | Apple M4, 4 performance and 6 efficiency cores |
| Memory | 16 GB |
| Operating system | macOS 15.7.3, arm64 |
| CPU governor | macOS has none; low power mode off, on mains power |
| Compiler | Apple clang 17.0.0 |
| Build | CMake preset `bench` (Release), `-O3 -DNDEBUG -std=c++20` |

<!-- /laptop -->

The benchmark program prints these with every run. The desktop and a few idle programs
were open, and used less than one of the ten cores when the runs below began.

**The stack** runs on <!-- stack.machine -->one EC2 m7g.xlarge in Singapore (4 Graviton vCPUs, 16 GB)<!-- /stack.machine -->. Every
service, both databases, the monitoring and the load generator share its processors, so a service with
a machine of its own would do better. Its Simulator follows the real Binance feed.

## Engine

How fast the C++ engine works through recorded market data, without a strategy. In the live Simulator
the records reach the engine through a queue between two threads, so two kinds of queue are compared:
a lock-free ring, and the same queue with an ordinary lock.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="benchmarks/engine-throughput-dark.svg">
  <img alt="Bar chart of engine throughput: alone in memory, behind each queue, and reading from disk" src="benchmarks/engine-throughput-light.svg">
</picture>

<!-- engine -->

|  | Records a second | p99 match latency | of that, inside the engine |
| --- | --- | --- | --- |
| Engine alone, records in memory | 2.73 million |  |  |
| Engine alone, reading the Tape from disk | 0.64 million |  |  |
| Behind the lock-free ring | 2.31 million | 5.4 µs | 0.46 µs |
| Behind the queue with a lock | 0.94 million | 10.2 µs | 0.46 µs |

Measured on 2026-12-30 at commit `5ea5b31`, on a laptop that was quiet. Each number is the median of 10 repetitions. The p99 match latency ranged from 4.6 to 7.3 µs behind the ring, and from 9.0 µs to 1.6 ms behind the lock. Throughput is over the first 1,000,000 market records of a recorded day. Latency is at 100,000 commands a second.

<!-- /engine -->

The match latency is from the moment an Order was due until the engine had dealt with it, wait in the
queue included. Most of it is that wait.

The live Simulator runs one engine per symbol, each on its own thread:

<!-- live-engines -->

| Market data | Records a second |
| --- | --- |
| BTCUSDT and ETHUSDT, one engine each | 2.69 million |
| BTCUSDT alone | 1.64 million |
| ETHUSDT alone | 2.32 million |

Measured on 2026-12-30 at commit `5ea5b31`, on a laptop that was quiet. Each number is the median of 10 repetitions.

<!-- /live-engines -->

- **Harness:** [`cpp/benchmarks`](../cpp/benchmarks/README.md)
- **Repeat it:** `uv run cmake --workflow --preset bench`, then
  `build/bench/cpp/benchmarks/meridian_benchmarks data/tapes/tardis-binance/2026-12-01`, and with
  `--benchmark_filter=LiveThroughput --benchmark_repetitions=5` for the live engines
- **It does not show** real bursts. Records arrive evenly spaced in the latency runs, and as fast as
  possible in the others.

## Backtests

A whole recorded day with the reference strategy in Python, which is called on every trade and every
change of the best price:

<!-- backtests -->

| Tape | Market records | Time | Records a second |
| --- | --- | --- | --- |
| 1 day of BTCUSDT | 5,921,119 | 14.8 s | 0.40 million |
| 7 days of BTCUSDT from the recorder | **not measured yet** |  |  |

Measured on 2026-12-30 at commit `5ea5b31`, on a laptop that was quiet. The median of 3 runs.

<!-- /backtests -->

- **Harness:** the [Backtest command](../src/meridian/backtest/__main__.py) prints its own throughput
- **Repeat it:** `uv run python -m meridian.backtest data/tapes/tardis-binance/2026-12-01 --symbol
  BTCUSDT --out <new directory>`
- **It does not show** that a strategy makes money. The reference strategy exists to give the engine
  work. A strategy that computes more is slower.

Preparing and checking such a day:

<!-- tools -->

| One imported day, both symbols |  |
| --- | --- |
| Tape records | 19,586,060 |
| Import of the downloaded day | 282 s |
| Coverage report | 31 s |

Measured on 2026-12-30, on a laptop that was quiet.

<!-- /tools -->

Repeat these with `uv run python -m meridian.tardis 2026-12-01`, which needs the day's old Tape
deleted, and `uv run python -m meridian.coverage data/tapes/tardis-binance/2026-12-01`.

## Rebuilding the Simulator

The live Simulator keeps nothing but its Tape. This test kills it with `kill -9` at random moments
while it trades, starts it again, and compares its book, fills and output hash with an engine that was
never killed.

<!-- crash-loop -->

|  |  |
| --- | --- |
| Rebuilds after a kill, all identical | 100 |
| Median time to answer again | 0.447 s |
| Longest | 0.842 s |
| With an empty Tape | 0.245 s |
| With the last Tape, 140,180 records | 0.84 s |

Measured on 2026-12-30 at commit `5ea5b31`, on a laptop that was quiet. With the proportional Queue model. With the pessimistic one all 100 rebuilds were identical too, with a median of 0.484 s.

<!-- /crash-loop -->

- **Harness:** [`tests/test_simulator_crashes.py`](../tests/test_simulator_crashes.py)
- **Repeat it:** `MERIDIAN_CRASH_KILLS=100 uv run pytest tests/test_simulator_crashes.py`
- **It does not show** the time on a real market. The market in this test is generated and its Tape
  short, and the time grows with the Tape
  ([estimate](design.md#rebuilding-the-simulator-takes-longer-every-day)). A power failure is not
  tested either.

## Load test

Thousands of Bots, each with an Account and a key of its own, send Orders to the gateway at a fixed
rate. The clock runs from the moment an Order was due until the gateway saved the Simulator's
acceptance. Refused Orders are not in p50 and p99, and have a column of their own.

**The goal was <!-- load.goal -->500<!-- /load.goal --> Orders a second for 10 minutes with p99 under
50 ms. It was missed by far.** p99 crosses 50 ms between <!-- load.knee -->68.8 and 75<!-- /load.knee --> Orders
a second.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="benchmarks/load-latency-dark.svg">
  <img alt="Dot chart of the time until an Order is confirmed at each rate, p50 and p99, against the goal" src="benchmarks/load-latency-light.svg">
</picture>

<!-- load-tests -->

Measured on 2026-12-29 with 2,000 Bots, before the gateway refused new Orders under overload.

| Orders a second | Held for | Confirmed a second | Refused a second | p50 | p99 | Gateway CPUs |
| --- | --- | --- | --- | --- | --- | --- |
| 25 | 60 s | 25 | 0 | 13.9 ms | 22.7 ms | 0.38 |
| 40 | 600 s | 40 | 0 | 19.3 ms | 43.3 ms | 0.74 |
| 50 | 60 s | 50 | 0 | 15.2 ms | 29.4 ms | 0.69 |
| 62.5 | 60 s | 62.5 | 0 | 17.3 ms | 38.8 ms | 0.82 |
| 65.7 | 60 s | 65.7 | 0 | 18.2 ms | 55.6 ms | 0.86 |
| 65.7 | 60 s | 65.7 | 0 | 18.5 ms | 52.2 ms | 0.86 |
| 68.8 | 60 s | 68.8 | 0 | 19.2 ms | 78.3 ms | 0.9 |
| 68.8 | 60 s | 68.8 | 0 | 19.0 ms | 44.3 ms | 0.9 |
| 68.8 | 60 s | 68.8 | 0 | 19.1 ms | 53.3 ms | 0.91 |
| 75 | 60 s | 75 | 0 | 22.1 ms | 141.2 ms | 0.97 |
| 75 | 60 s | 75 | 0 | 21.9 ms | 66.5 ms | 0.97 |
| 100 | 60 s | 99.9 | 0 | 42.3 ms | 302.4 ms | 1.03 |
| 100 | 60 s | 100 | 0 | 40.6 ms | 157.9 ms | 1.03 |
| 500 | 600 s | 2.9 | 0 | never | never | 0.92 |

Measured on 2026-12-30 with 2,000 Bots, since the gateway refuses new Orders under overload.

| Orders a second | Held for | Confirmed a second | Refused a second | p50 | p99 | Gateway CPUs |
| --- | --- | --- | --- | --- | --- | --- |
| 25 | 60 s | 25 | 0 | 14.6 ms | 26.3 ms | 0.38 |
| 40 | 600 s | 40 | 0 | 20.1 ms | 47.8 ms | 0.76 |
| 50 | 60 s | 50 | 0 | 15.1 ms | 30.7 ms | 0.68 |
| 62.5 | 60 s | 62.5 | 0 | 18.3 ms | 43.5 ms | 0.84 |
| 65.7 | 60 s | 65.7 | 0 | 18.9 ms | 46.1 ms | 0.88 |
| 68.8 | 60 s | 68.8 | 0 | 19.7 ms | 72.3 ms | 0.91 |
| 68.8 | 60 s | 68.8 | 0 | 19.5 ms | 55.9 ms | 0.91 |
| 75 | 60 s | 75 | 0 | 21.5 ms | 68.9 ms | 0.96 |
| 75 | 60 s | 75 | 0 | 22.9 ms | 71.4 ms | 0.97 |
| 100 | 60 s | 94.5 | 5.5 | 186.3 ms | 262.0 ms | 1.02 |
| 500 | 600 s | 73.1 | 427 | 240.6 ms | 390.0 ms | 1.02 |

Measured on 2026-12-30 with 2,000 Bots, since fills also come before new Orders.

| Orders a second | Held for | Confirmed a second | Refused a second | p50 | p99 | Gateway CPUs |
| --- | --- | --- | --- | --- | --- | --- |
| 25 | 60 s | 25 | 0 | 13.5 ms | 24.5 ms | 0.36 |
| 40 | 600 s | 40 | 0 | 17.7 ms | 40.4 ms | 0.71 |
| 50 | 60 s | 50 | 0 | 13.2 ms | 25.9 ms | 0.65 |
| 62.5 | 60 s | 62.5 | 0 | 15.8 ms | 39.3 ms | 0.79 |
| 68.8 | 60 s | 68.8 | 0 | 16.7 ms | 37.4 ms | 0.85 |
| 75 | 60 s | 75 | 0 | 17.9 ms | 54.7 ms | 0.93 |
| 75 | 60 s | 75 | 0 | 18.4 ms | 144.7 ms | 0.93 |
| 100 | 60 s | 88 | 12.1 | 191.7 ms | 282.6 ms | 0.99 |
| 500 | 600 s | 69.1 | 430.9 | 245.9 ms | 445.3 ms | 0.99 |

<!-- /load-tests -->

- **Why it stops there:** the gateway is one Python process, so it can use one processor. An Order
  takes about <!-- load.cpu-per-order -->12 ms<!-- /load.cpu-per-order --> of it.
- **Above that it confirms what it can and refuses the rest.** At <!-- load.goal -->500<!-- /load.goal -->
  Orders a second it kept confirming about <!-- load.overload-acks -->69.1<!-- /load.overload-acks --> a second for
  the whole <!-- load.overload-minutes -->10<!-- /load.overload-minutes --> minutes, and 99 of 100 refusals came
  within <!-- load.refusal-p99 -->17.4 ms<!-- /load.refusal-p99 -->. No Order was lost or left without an answer. A confirmed
  Order took <!-- load.overload-p50 -->245.9 ms<!-- /load.overload-p50 --> at the median, because it waits for its turn.
- **Fills come first.** New Orders wait while fills do, so in that run the gateway recorded every fill
  within <!-- load.fills-late -->0.64 seconds<!-- /load.fills-late -->. The version before confirmed a few more Orders a
  second, but recorded fills up to <!-- load.fills-late-before -->134 seconds<!-- /load.fills-late-before --> late.
- **The first of the three runs shows the gateway without any of this.** It collapsed: it
  confirmed <!-- load.collapse-acks -->2.9<!-- /load.collapse-acks --> Orders a second, because it worked on
  requests that nobody waited for any more. Both changes are in [ADR 0023](adr/0023-a-gate-before-the-app-refuses-submits-under-overload.md). The load generator
  was overloaded in that run too, so the number is not a clean measure of the gateway.

During the <!-- load.steady-minutes -->10<!-- /load.steady-minutes --> minutes at <!-- load.steady-rate -->40<!-- /load.steady-rate --> Orders a second, two attacks ran as well:

- **The limit per Account held.** One Account sent <!-- load.limit-sent -->12,100<!-- /load.limit-sent -->
  Orders on top. Its limit allows at most <!-- load.limit-allowed -->6,160<!-- /load.limit-allowed -->;
  the gateway took <!-- load.limit-taken -->6,149<!-- /load.limit-taken --> and refused <!-- load.limit-refused -->5,951<!-- /load.limit-refused -->. No other Bot was refused.
- **Accounts stayed apart.** All <!-- load.foreign-refused -->2,344<!-- /load.foreign-refused --> attempts to
  reach another Bot's Account were refused, and <!-- load.own-lists -->586<!-- /load.own-lists --> lists of a Bot's own Orders held none of another's.

In the overloaded run the limit per Account was not reached, because the gateway refused most of that
Account's Orders for overload first. Accounts stayed apart there too.

- **Harness:** [`src/meridian/loadtest`](../src/meridian/loadtest/README.md)
- **Repeat it:** `uv run python -m meridian.loadtest knee --project <name> --target <name> --seconds
  60`, and `run --rate 40 --seconds 600` for the long one
- **It does not show** bursts, which wait longer than evenly spaced Orders, or Bots that also hold
  live streams open, which costs the gateway more. Orders to the Binance testnet are not in it.

## Chaos on the stack

Bots trade while parts of the system are killed, frozen, restarted or cut off. Afterwards every Order
must exist once, and the books must match the exchange. These runs were on the stack with the real
Binance feed, one Account on the real Binance testnet and two on the Simulator.

**Result: <!-- chaos.totals -->0 duplicates and 0 differences over 4,664 Orders, 2,875 fills and 30 faults<!-- /chaos.totals -->.**

<!-- chaos.compose -->

| Scenario | Faults | Orders | Under way when a fault struck | Fills | Placed or booked twice | Differences | Recovery, median and longest |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `kill-gateway` | 3 | 276 | 19 | 189 | 0 | 0 | 5.8 s, 5.9 s |
| `kill-ledger` | 3 | 584 | 20 | 395 | 0 | 0 | 6.9 s, 6.9 s |
| `kill-simulator` | 3 | 467 | 110 | 225 | 0 | 0 | 3.1 s, 3.4 s |
| `freeze-simulator` | 3 | 419 | 72 | 285 | 0 | 0 | 3.5 s, 3.6 s |
| `restart-redpanda` | 3 | 1,735 | 658 | 980 | 0 | 0 | 11.6 s, 11.6 s |
| `drop-network` | 12 | 869 | 211 | 585 | 0 | 0 | 1.2 s, 2.5 s |
| `delay-network` | 3 | 314 | 19 | 216 | 0 | 0 | 0.9 s, 1.0 s |

Measured on 2026-12-30.

<!-- /chaos.compose -->

<!-- chaos.recovery-chart -->

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="benchmarks/recovery-dark.svg">
  <img alt="Dot chart of the time to recover" src="benchmarks/recovery-light.svg">
</picture>

<!-- /chaos.recovery-chart -->

**Recovery** runs from the start of the repair until a fill of a new Order is booked. The Simulator and
the testnet are timed apart, and the slower one counts, because one trades on while the other is down.
On Compose the harness starts a killed service again after 3 seconds, and that wait is not in the time.

- **`restart-redpanda` met two limits.** The Bots send without pauses while a fault lasts, so the
  gateway refused some submits with its limit per Account, and the testnet rejected some Orders with a
  limit of its own.
- **Harness:** [`src/meridian/chaos`](../src/meridian/chaos/README.md)
- **Repeat it:** `uv run python -m meridian.chaos --project <name> --target <name> all`
- **It does not show** an Order left open on the testnet without a fill, because the comparison with
  the testnet covers balances and fills only. On the Simulator it is covered. The connection to the
  testnet itself was not cut.

## Chaos on Kubernetes

The same check while Kubernetes pods are killed ([#54](https://github.com/justin-theodorus/meridian/issues/54)).

<!-- chaos.kind -->

| Scenario | Faults | Orders | Under way when a fault struck | Fills | Placed or booked twice | Differences | Recovery, median and longest |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `kill-gateway` | 3 | 305 | 57 | 209 | 0 | 0 | 10.7 s, 10.7 s |
| `kill-ledger` | 3 | 579 | 41 | 392 | 0 | 0 | 10.1 s, 10.1 s |
| `kill-simulator` | 3 | 418 | 84 | 230 | 0 | 0 | 4.0 s, 4.3 s |
| `freeze-simulator` | 3 | 342 | 101 | 235 | 0 | 0 | 10.7 s, 11.7 s |
| `restart-redpanda` | 3 | 3,393 | 1,388 | 2,026 | 0 | 0 | 30.9 s, 34.8 s |

Measured on 2026-12-29.

<!-- /chaos.kind -->

Here the clock starts when the pod dies, because Kubernetes replaces it by itself, so these times do not
compare with those above.

- **`kill-simulator` took 31.3 seconds before a fix.** The gateway waited that long to connect to the
  address of the dead pod. It now gives up after 2 seconds and tries again
  ([#109](https://github.com/justin-theodorus/meridian/pull/109)).
- **`restart-redpanda` takes either about 12 to 15 seconds or more than 30.** We have not looked into
  why.

## Realism

Would the Simulator have filled an Order when a real exchange did? A Bot traded on the Binance testnet
for two nights, and the same Orders were then replayed in the Simulator on a Tape of the same hours. A
**Queue model** is the Simulator's guess at how fast the line in front of a waiting Order gets shorter.
It has two, proportional and pessimistic.

**Neither describes the testnet well.** Orders that had to wait took about three times as long there.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="benchmarks/realism-dark.svg">
  <img alt="Bar chart of the median time a waiting Order took to fill on the testnet and under both Queue models" src="benchmarks/realism-light.svg">
</picture>

<!-- realism -->

|  | 27 to 28 December 2026 | 28 to 29 December 2026 |
| --- | --- | --- |
| Orders compared | 1,246 | 1,285 |
| Of these, waited in both markets | 641 | 739 |
| Median time to fill, testnet | 18.4 s | 17.7 s |
| Median time to fill, proportional model | 6.3 s | 5.6 s |
| Median time to fill, pessimistic model | 7.3 s | 6.2 s |
| Mismatch, proportional model | 0.0283 | 0.0292 |
| Mismatch, pessimistic model | 0.0272 | 0.0269 |
| Stretches won, proportional to pessimistic | 1 to 9 | 0 to 10 |

<!-- /realism -->

**Mismatch** is 0 if both markets filled an Order alike, and 1 if one filled it at once and the other
never. Each night was also cut into ten equally long **stretches**, to see which model came closer in
most of them. The pessimistic one did on both nights, but only by a little, and much of its lead is only
that it is slower.

- **Harness:** [`src/meridian/realism`](../src/meridian/realism/README.md)
- **Full report:** [`realism-report.md`](realism-report.md), with what limits the answer
- **It does not show** the error against the real Binance. The testnet is a market of its own, with
  other traders and other lines.

## Coverage

How much of the market the recorder catches over 7 days, on a small server in Singapore.
An hour is **covered** if the picture of the market was complete when it ended. **Complete time** is
stricter: the exact share of the time with a complete picture.

<!-- coverage -->

> **Not measured yet.** This section gets its numbers when the run is done.

<!-- /coverage -->

- **Harness:** [`src/meridian/coverage`](../src/meridian/coverage/__main__.py)
- **Repeat it:** `uv run python -m meridian.coverage <Tape directory>`
- **It does not show** lost trades. Binance numbers its changes of the book, and only holes in those
  numbers are found.

## What is published

Only charts and statistics. Recorded market data, and data from Tardis.dev, never go into the
repository, and a CI check refuses them.
