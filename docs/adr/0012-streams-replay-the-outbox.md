# The Account stream replays the outbox

`WS /v1/stream` must let a client that reconnects resume without missing anything. The transactional outbox already holds every Order change and fill of an Account, numbered in the order they were committed, so the gateway reads the stream from there and an outbox position is the client's cursor. We considered pushing events from memory, which loses whatever happens while a client is away, and consuming them back from the bus, which would make the dashboard depend on Redpanda and give no order between Orders and fills.

The gateway's own role can therefore read the outbox, under row-level security like every Account-scoped table (ADR 0010). A stream is woken in memory after a commit, which works because one gateway runs per database; Postgres's `NOTIFY` was left out because it makes all commits that use it wait for each other.

Positions and P&L are not events. They are sent as they stand, read in the same database snapshot as the last event before them, and again when the Mid moves them. They come from the gateway's Exposure (ADR 0004), so they never lag behind the Orders next to them as the Ledger's can.

A cursor that is not one of the Account's outbox rows is answered with a snapshot instead of a replay. Outbox rows may therefore be deleted once published: a client that was away for longer gets a snapshot and must replace its state with it. The one exception is cursor 0, from before an Account's first event, which replays from the start; once rows are deleted it must get a snapshot too.
