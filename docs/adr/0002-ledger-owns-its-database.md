# The Ledger owns its database and learns of fills only through the event bus

Writing Journal entries in the same transaction as fills would make drift impossible and the bus unnecessary. We keep the Ledger in its own database, fed only by events from the gateway's transactional outbox, so that order handling and bookkeeping can fail, restart and scale independently. The drift this allows is exactly what the chaos runs and broker reconciliation are there to prove absent.

Balances and positions are read through the gateway, which stays the only public entry point. It checks that the caller may address the Account and then asks the Ledger's internal read API over HTTP. That API has no authentication, so its port is never published. The gateway's positions carry its own Exposure next to the Ledger's position, and the two can differ until the Ledger has booked the latest fills. When the Ledger is down only these reads fail; Orders carry on.

Reconciliation is the one thing that this API also writes: the gateway passes on the Venue's records and its own positions, and the Ledger compares them with the books and keeps the report.
