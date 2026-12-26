# Fill realism: proportional queue model and Consumed liquidity

Recorded L2 data cannot say whether a cancel at our price was ahead of us or behind, and it never learns that our own orders took liquidity. The Simulator therefore uses a proportional Queue model by default (pessimistic is selectable and every result names its model), fills a resting order in full when the market trades through its price, and holds Consumed liquidity back from Market liquidity until the Tape next updates that level, taking the smaller of the Tape size and what is left. Without the last rule, a strategy could fill against the same recorded size repeatedly, which is the main way candle and naive L2 backtests overstate returns.

The pessimistic model never moves a Queue estimate for a decrease without trades, even when the level becomes smaller than the estimate. It is the lower bound on fills, so it does not trade that away for plausibility.

Consumed liquidity affects only what later incoming orders can take. Queue estimates and the best bid and ask go by the size the Tape shows, because in the recorded market that size is still there. The first snapshot or update of a consumed level leaves the smaller of its size and what was left; the one after it counts in full.

A run has one Queue model, and every accepted event names it. The live Simulator writes a pessimistic choice to its Tape as the first record, because a replay under another model would change fills it already reported. A Tape without that record is proportional.

The engine charges each fill a fee in the Quote asset: the taker rate for what an order fills on arrival, the maker rate once it rests. Fees round up to the next 0.00000001, so splitting an order never makes it cheaper. Both rates are zero unless a run names others, and its results name them. A fill with a fee is hashed with a tag of its own, so runs without fees keep their output hashes. The live Simulator charges no fees yet: its rates would have to go on its Tape, as the Queue model does, because a replay with other rates would change fills it already reported.
