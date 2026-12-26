# Account isolation is enforced by Postgres row-level security as well as query filters

Every Account-scoped table in both the gateway and Ledger databases has a row-level security policy keyed on a per-transaction account setting, in addition to explicit account filters in queries. A forgotten filter then returns no rows instead of another Account's data, and the isolation test checks both layers. The cost is setting the account on every transaction and a separate role for Operator and cross-Account jobs such as Reconciliation.

In the gateway database two reads happen before an Account is chosen, so they have their own per-transaction settings: a signed-in User sees and creates their own rows in `accounts` through a user setting, and authentication finds the one `api_keys` row matching a presented key through a key-hash setting. Once an Account is chosen, the transaction is narrowed to that Account alone.

Two jobs in the gateway start without an Account: send recovery, and following the updates of Orders at an external Venue after a restart. Instead of a role that sees every row, they call `accounts_with_unacknowledged_orders()` and `accounts_with_open_orders()`, database functions that run as the tables' owner and return only Account IDs and their Venues. The gateway then reads each Account's Orders in a transaction scoped to that Account.
