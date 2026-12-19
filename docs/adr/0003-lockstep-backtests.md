# Backtests run in lockstep on one thread; the SPSC ring is for the live Simulator only

A Python strategy reacting to ticks on a separate engine thread would make order arrival depend on thread timing and break the same-output-hash guarantee. Backtests step the engine, call the strategy, and feed its orders back before the next Tape record, all on one thread. The lock-free ring buffer sits between market data ingest and the engine thread in the live Simulator, which is where it is benchmarked. Simulated latency is measured in event time, never wall time.
