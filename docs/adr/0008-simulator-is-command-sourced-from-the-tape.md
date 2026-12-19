# The live Simulator is rebuilt from the Tape, and fill IDs come from Tape offsets

The live Simulator writes every incoming command to the Tape before matching it, and recovers from any crash by replaying the Tape through the same deterministic engine. Each fill's ID is derived from its Tape offset, so a fill re-emitted during recovery carries the same ID and is dropped by the gateway's unique constraint on fill IDs. We chose this over periodic book snapshots because snapshots lose whatever happened since the last one; snapshots may be added later purely to shorten recovery.
