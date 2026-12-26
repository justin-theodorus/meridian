# Engine benchmarks

Measures how fast the engine replays a Tape and how long an order takes to match, behind the
lock-free `SpscRing` and behind the `MutexQueue` baseline. Both satisfy the `SpscQueue` concept, and
every run fails unless the output hash equals that of a single-threaded replay.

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
- `OneThread`: the engine alone on the same records, without a queue.
- `OneThreadFromTape`: the same on one core, including reading, decompressing and decoding the Tape.

`MatchLatency` adds a Participant order after every tenth market event, because the Tape holds none,
and measures those orders only. Commands arrive evenly spaced; real market data comes in bursts.

- `match_*`: from the moment the order was due until the engine had processed it, so it includes
  the queue and any wait behind a slow command.
- `engine_*`: the part of that spent inside the engine.

Both queues are polled in a spin loop. That isolates the cost of the queue itself and keeps two
cores busy.
