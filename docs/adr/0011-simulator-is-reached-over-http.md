# The gateway reaches the live Simulator over HTTP, and a lookup shuts out late submits

The live Simulator is its own process, so that it can be killed and restarted on its own. One Python process owns its Tape: it normalizes the live feed, takes orders over HTTP, writes both to the Tape in one order, and only after the fsync hands each record to the C++ engine thread of its symbol through an SPSC ring (ADR 0017). Commands that arrive together share one fsync. An order is acknowledged once it is on disk, not once it is matched, because from then on every restart matches it the same way.

Send recovery may resend an Order only if the earlier submit can no longer arrive. A lookup that finds nothing therefore returns an ID that a later submit of that order must carry, so a submit still in flight from a killed gateway is refused however late it arrives. The IDs live in memory only: a restart of the Simulator also ends every connection such a submit could still arrive on. Nothing between the two may therefore hold requests back and send them again on a new connection. A Venue client order ID is never usable twice, which makes repeating a submit safe as well.

Fills, cancels and expiries are read by long polling. The cursor is the Tape offset of the last command dealt with, so it stays valid across a restart of the Simulator, and asking for the next batch acknowledges the last one.

Orders are refused while a symbol's book is out of sync or the feed is disconnected, because they would match Market liquidity that may be long gone.

## Considered Options

- WebSocket stream for fills: pushes sooner by one request, but needs its own acknowledgements and dead-connection detection.
- gRPC: another toolchain for five calls between two of our own services.
- Tape writer and server in C++: no copy between languages, but a second implementation of the Tape format's recovery and of the Binance normalizer.
