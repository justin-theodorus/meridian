# The Ledger owns its database and learns of fills only through the event bus

Writing Journal entries in the same transaction as fills would make drift impossible and the bus unnecessary. We keep the Ledger in its own database, fed only by events from the gateway's transactional outbox, so that order handling and bookkeeping can fail, restart and scale independently. The drift this allows is exactly what the chaos runs and broker reconciliation are there to prove absent.
