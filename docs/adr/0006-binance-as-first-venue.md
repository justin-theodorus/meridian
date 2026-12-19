# Binance spot testnet is the first external Venue, and its public feed is the only market data source

Binance spot is the one venue found with all three of: a free public L2 diff stream with update IDs and a documented gap rule plus a deep REST snapshot, a testnet reachable without KYC, and duplicate client order IDs rejected and queryable. Binance mainnet is closed to Singapore residents, which does not matter here because Meridian only uses the testnet and public market data. Backtest history is the free first-of-month raw Binance days from Tardis.dev plus whatever the live recorder accumulates; we accepted little history in exchange for one normalizer and simulator-vs-testnet comparisons on the same market.

## Considered Options

- OKX demo: sequenced L2 feed, but demo API access for Singapore accounts unconfirmed.
- Coinbase Exchange sandbox: real matching, but its L2 stream is unsequenced and needs auth.
- Bybit for free multi-week history: Singapore residents are restricted, and backtesting on one venue while trading on another weakens the realism comparison. Remains addable later behind its own adapter.
