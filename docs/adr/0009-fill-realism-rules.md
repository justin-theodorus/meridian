# Fill realism: proportional queue model and Consumed liquidity

Recorded L2 data cannot say whether a cancel at our price was ahead of us or behind, and it never learns that our own orders took liquidity. The Simulator therefore uses a proportional Queue model by default (pessimistic is selectable and every result names its model), fills a resting order in full when the market trades through its price, and holds Consumed liquidity back from Market liquidity until the Tape next updates that level, taking the smaller of the Tape size and what is left. Without the last rule, a strategy could fill against the same recorded size repeatedly, which is the main way candle and naive L2 backtests overstate returns.

The pessimistic model never moves a Queue estimate for a decrease without trades, even when the level becomes smaller than the estimate. It is the lower bound on fills, so it does not trade that away for plausibility.

Consumed liquidity affects only what later incoming orders can take. Queue estimates and the best bid and ask go by the size the Tape shows, because in the recorded market that size is still there. The first snapshot or update of a consumed level leaves the smaller of its size and what was left; the one after it counts in full.

A run has one Queue model, and every accepted event names it. The live Simulator writes a pessimistic choice to its Tape as the first record, because a replay under another model would change fills it already reported. A Tape without that record is proportional.
