# A Bot's submit waits for the Venue and refuses what a Backtest refuses

A strategy written for Backtests calls `submit` and gets an order ID, or None if the order was refused. Live, an Order can still be rejected by its Venue after the gateway has saved it, and the strategy interface has no callback for that. A strategy told that such an Order is open would count it in its Exposure forever. So a Bot's `submit` returns only once `WS /v1/stream` shows that the Venue took the Order or rejected it. The strategy runs on a thread of its own, one callback at a time, and what arrives meanwhile waits. After 15 seconds without an outcome, which is longer than the gateway gives a Venue to answer, the Order counts as open, because it may still reach the Venue.

A Backtest refuses new orders while a symbol's book is out of sync or older than `MAX_BOOK_AGE_NS`. A Bot does the same with the same limit, before anything is sent. The book is the one in the last tick the strategy was given: it is out of sync when the tick has no prices, and its age counts from when the Simulator published the last change to the top of the book. Trades alone do not count, because they go on while depth updates are lost. Changes deeper in the book make no tick, so a top of the book that stands still for five seconds is refused too, although a Backtest would go on. We accept that, because a stopped Simulator or bus looks exactly the same, and for the symbols traded here it is far more likely.

A submit without a clear answer is sent again with the same Idempotency key. After a minute the Bot ends with an error instead of guessing whether the Order exists. A retry can place an Order at a price that is up to a minute old; as a limit Order it never trades at a worse one.

## Considered Options

- Returning an ID at once and submitting in the background: faster, but every refusal would need a new callback, which strategies written for Backtests do not have.
- Refusing by the age of the connection instead of the tick: the gateway keeps its streams open while the bus is away, so a dead market would look current.
