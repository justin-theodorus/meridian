# An event that can never be booked goes to a dead-letter topic

The Ledger used to stop at any event it could not book, and one bad event then held up every Account on its partition. Now an event that is itself wrong is moved to the `dead-letters` topic, with its key, value and headers and the reason, and the Ledger carries on. The offset is committed only once the bus has confirmed the dead letter, so none is lost, though a crash in between can add it twice.

Only what the event itself causes sends it there:

- it is not a valid event: not JSON, an unknown type, a missing field, or a value or text beyond the limits in `meridian.bus.events`, which are what the Ledger can store;
- the Ledger refuses it: a fill without a positive price and quantity, a Venue fill that is already booked under another event ID, or an event of a type that it does not book.

Everything else still stops the Ledger, which restarts and tries the same event again: a database or bus that is away, a deadlock, a missing table or privilege, a value the database refuses all the same, an entry that does not sum to zero, any other bug. Those would fail the next events as well, and moving them all aside would empty the books without a sound. If the dead-letter topic itself cannot be written, the Ledger stops too.

Later events of the same Account are booked as if the dead letter had never been sent. We considered holding them back until someone repairs it, which keeps the books in order but freezes an Account's balances over one event. So until a repair, the Account's books miss that event:

- after a fill, the holdings, the position and the realized P&L of later sales are off, and Reconciliation reports the fill and the differences for an Account on an external Venue;
- after a Venue grant or Venue reset, the Reconciliation period it should have started does not exist, and a Reconciliation is refused rather than wrong.

A dead letter's event ID is not recorded as processed, so a corrected event can be sent under the same ID. A fill sent late is booked in its new place, which can change realized P&L (ADR 0005). It must not be sent once a later Venue reset is booked, because that reset already accounts for it. A Venue grant or Venue reset must not be sent once later events are booked: a reset would wipe those, and either would start its period after them. There is no tool for repairs yet.

An event type or value, such as a symbol, that the Ledger does not know used to stop it until it was upgraded, and is now a dead letter. So the Ledger must be deployed before a gateway that sends a new one.

Ticks do not go there. They are not events of an Account and the next one replaces a bad one, so the gateway skips it (ADR 0013).
