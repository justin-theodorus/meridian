# The realism report replays the live Orders, not the strategy

The report compares what the Binance testnet did with a Bot's Orders with what the Simulator does with them under each Queue model. Running the strategy again on the Tape would not give the same Orders: it reacts to its fills, so the first fill that differs changes every Order after it. The report therefore replays the Orders themselves. It reads them from the gateway's history, and each enters the Simulator at the time it reached the testnet, so there is no simulated latency to choose. What it measures is the Simulator's fills, not whether a Backtest predicts a strategy's P&L.

The testnet has its own book and trades, while the Tape holds the public feed (ADR 0006). A difference between the two is therefore the difference between the markets and the Simulator's error together, and the report says so. Only the comparison between the Queue models is like for like, because both replays share the Tape and the arrivals. It counts only Orders that rested in both markets, since one that filled on arrival never waited in a queue.

The models are judged by one number per Order, the difference between the filled shares averaged over the hour after the Order arrived. The hour is the same for all, because dividing by the time each was open would let the last Orders of the run decide. Orders with less than an hour left before the comparison ends do not judge the models. Fill ratio alone ignores when an Order filled, and the time to fill alone leaves out the Orders that never did. A model is called better only if it is closer in nine of ten equally long stretches of the run, each at least ten minutes; otherwise the report says that the run does not tell them apart.

## Considered Options

- Running the strategy again: tests the whole Backtest, but its Orders cannot be compared one by one with the testnet's.
- Recording the testnet's own feed and replaying that: the same market on both sides, which would judge the Queue models more fairly. But the testnet's feed also shows the Bot's own Orders and the trades that filled them, so the Simulator would count them twice. It would also break the rule that the public feed is the only market data source (ADR 0006). It stays possible if the testnet turns out too different to say anything.
