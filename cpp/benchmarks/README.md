# Engine benchmarks

Measures how fast the engine replays a Tape and how long an order takes to match, behind the
lock-free `SpscRing` and behind the `MutexQueue` baseline. Both satisfy the `SpscQueue` concept.

These are not correctness tests and CI does not run them. Numbers count only when taken on the
fixed hardware, on mains power, with nothing else running:

```sh
uv run cmake --workflow --preset bench
build/bench/cpp/benchmarks/meridian_benchmarks data/tapes/tardis-binance/<day> \
  --benchmark_context=commit=$(git rev-parse --short HEAD) \
  --benchmark_repetitions=5 --benchmark_out=build/bench/results.json
```

- `--records=N` replays the first N market events of the Tape (default 1,000,000). They are held in
  memory a few times over.
- `--rate=N` sets the commands per second of the latency runs (default 100,000). Keep it well below
  the measured throughput, or the numbers only show how long the queue grew.

Every result starts with the CPU, memory, operating system, CPU governor, compiler and build flags.
macOS has no selectable governor, so its low power mode and power source stand in for it.

## What the numbers mean

`ReplayThroughput` is `records_per_second` over normalized market events, without a strategy. The
raw Venue messages that the Tape also holds are not counted.

- `SpscRing`, `MutexQueue`: one thread feeds the queue as fast as it can, another runs the engine.
  The records are already decoded in memory.
- `OneThread`: the engine alone on the same records, on one core. The queued runs also move and free
  each command and start a thread, so the difference is not the cost of the queue alone.
- `OneThreadFromTape`: the same, including reading, decompressing and decoding the Tape.

`LiveThroughput` is the same for the live Simulator's engines, which decode the records themselves
and run one thread per symbol.

- `BTCUSDT`, `ETHUSDT`: only that symbol's records, so one engine.
- `AllSymbols`: the records of both in Tape order, so two engines at once, fed by one thread. It
  takes at least as long as the busier symbol alone, so compare the times, not just the rates.

`MatchLatency` adds a Participant order after every tenth market event, because the Tape holds none,
and measures only how long those orders take to process, whether they fill at once or rest. Commands
arrive evenly spaced; real market data comes in bursts.

- `match_*`: from the moment the order was due until the engine had processed it, so it includes
  the queue and any wait behind a slow command.
- `engine_*`: the part of that spent inside the engine. The clock on Apple silicon ticks every 42 ns,
  so smaller differences mean nothing.

A run whose output hash differs from that of a single-threaded replay is reported as an error.

Both queues are polled in a spin loop. That isolates the cost of the queue itself and keeps two
cores busy.
