# Coins are Assets in the Ledger, balanced through a Trading clearing account

A fill moves one Asset in and another out (0.1 BTC in, 6,000 USDT out), so a Journal entry for it cannot balance per Asset on its own. Each traded coin is treated as an Asset with its own Ledger accounts, and both legs of a fill pass through a Trading clearing account per Asset, as in beancount and ledger-cli. This keeps quantities inside the Ledger, where they can be reconciled against the Venue's balances, at the cost of a less familiar chart of accounts.

## Considered Options

- Positions held as cost in the quote currency, quantity tracked outside the Ledger: simpler postings, but quantities could no longer be reconciled from the Ledger alone.
