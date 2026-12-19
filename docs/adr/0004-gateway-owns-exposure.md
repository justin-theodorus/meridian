# The gateway keeps its own Exposure; the Ledger is not consulted for risk

Because the Ledger learns of fills asynchronously (ADR 0002), a risk check that read it could pass several fast Orders against a stale position. The gateway therefore maintains Exposure (filled position plus open Orders on the same side) and Daily loss per Account, updated in the same transaction as each Order and fill, and checks limits against that. Positions thus exist in two places on purpose: the gateway's copy is for deciding, the Ledger's is for bookkeeping, and Reconciliation compares the two.
