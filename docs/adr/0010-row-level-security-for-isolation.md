# Account isolation is enforced by Postgres row-level security as well as query filters

Every Account-scoped table in both the gateway and Ledger databases has a row-level security policy keyed on a per-transaction account setting, in addition to explicit account filters in queries. A forgotten filter then returns no rows instead of another Account's data, and the isolation test checks both layers. The cost is setting the account on every transaction and a separate role for Operator and cross-Account jobs such as Reconciliation.
