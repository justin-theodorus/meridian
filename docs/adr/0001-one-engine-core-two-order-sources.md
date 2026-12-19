# One engine core with two order sources

Recorded crypto data is L2 (size per price level), so there are no individual market orders to queue against. The Simulator therefore holds two kinds of resting interest in one book: Market liquidity rebuilt from the Tape, and Participant orders from Accounts, strategies and bots. Participant orders match each other by price-time priority; against Market liquidity they fill only once their Queue estimate is exhausted, and they never alter the recorded Market liquidity.

## Considered Options

- Replay simulator only: cannot serve live paper trading or load-test bots trading with each other.
- Order-by-order matching engine only: has nothing to match against, since recorded data carries no per-order detail.
