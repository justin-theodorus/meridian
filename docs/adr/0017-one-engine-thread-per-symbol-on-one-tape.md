# The live Simulator runs one engine thread per symbol, on one Tape

Each symbol of the live Simulator has its own engine on its own thread, fed by its own SPSC ring. One thread still writes the single Tape, then hands each record to its symbol's engine. Symbols share nothing in the engine, so each one gets the same fills and the same output hash as if it were the only one.

Order and fill IDs are Tape offsets, and the gateway holds fill IDs unique per Venue. One Tape keeps them unique across symbols without a change to their form. A Tape from before this decision therefore recovers to the same fill IDs.

There is no output hash over all symbols any more, because their engines do not emit in one order. `GET /v1/progress` reports a hash per symbol, with the Tape offset that symbol is matched up to. The single hash was never stored, so nothing has to be converted.

The updates for the gateway still come in Tape order, because their cursor is one Tape offset (ADR 0011). An update waits until every engine has matched the records before it. Matching never waits for another symbol, but hearing of a fill can wait for the slowest engine. A full ring also makes the one feeding thread wait, and with it every symbol. When one engine fails, the whole Simulator stops, and a restart recovers all symbols. That replay still runs on one thread, so recovery is no faster than before.

Backtests keep one engine on one thread for all their symbols (ADR 0003).

## Considered Options

- One Tape per symbol: also spreads the fsyncs, but offsets repeat across symbols, so fill IDs would need the symbol in them and existing Tapes a conversion. An update cursor would need one offset per symbol.
- A cursor per symbol on one Tape: no waiting for the slowest engine, but it changes the interface to the gateway to save a wait that lasts only as long as an engine is behind.
