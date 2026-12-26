# The live Simulator publishes ticks straight to the bus, and the gateway keeps the Mids in memory

The live Simulator already follows the market, so it publishes the top of the book, the Mid and the public trades of each symbol to the `ticks` topic. Marks and Simulator fills thus come from the same book. Ticks do not go through a transactional outbox like Orders and fills: there is no database change they must agree with, and writing twenty rows a second to Postgres would buy nothing. The Simulator never waits for the bus. While the bus is away ticks are dropped, and the first one after it states the whole top of the book again.

A symbol gets at most one tick per 100 ms, and none while nothing changes. Each tick is complete in itself, so the latest one is all a new reader needs. While the Simulator has no current book, the tick says so by having no prices.

The gateway follows the topic without a consumer group and keeps the latest Mids in memory. When it starts, it reads the end of the topic, and looks up by time the last tick before 00:00 Singapore time for the Mid that Daily loss is measured from (ADR 0004). It takes no Orders until it has them, or for five seconds if the bus does not answer. The topic therefore keeps two days of ticks. An outage of the bus or the Simulator leaves the last Mid in use: it is old, but newer than the alternatives in most cases, and rejecting every Order would stop Binance-routed Accounts over a fault of the Simulator.

`WS /v1/market` relays the ticks as they come. It has no cursor, because old ticks are of no use to a client that reconnects. A client that falls too far behind is disconnected instead of silently missing trades.

## Considered Options

- Ticks from the recorder: it runs on another instance, and its feed is not the book that Simulator fills come from.
- Saving the Mid at 00:00 in the gateway database: a gateway that is down at midnight would miss it, and would need the bus to find it anyway.
