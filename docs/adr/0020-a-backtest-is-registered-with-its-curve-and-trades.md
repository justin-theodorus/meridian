# A Backtest is registered with its curve and trades

The Backtest command sends the gateway each finished run together with its P&L curve and trades, and the gateway keeps them in its own database. The results location is stored and shown as text only. The gateway never opens it.

A run happens where the Tape is, often a laptop, while the gateway runs in a container elsewhere, so the path usually means nothing to the gateway. Where it does mean something it is worse: a path in a request would let any User or Bot make the gateway read a file of their choice. Restricting it to one directory would need a volume shared between the gateway and every machine that runs Backtests.

A long run does not fit in a request, so the command thins the curve to at most 2,000 points and sends the first 5,000 trades. Thinning keeps the lowest and highest P&L and the deepest drawdown of each stretch, with the drawdown calculated from the full curve first, so the maximum drawdown on the page is that of the run. The page says when trades are missing. The Parquet files stay the complete results.

A Backtest belongs to a User, not to an Account, because it trades on none. The command uses an API key of any of the User's Accounts, which may register runs but not read them. The figures are what the client says they are: the gateway does not repeat the run, but the Tape hash, output hash and Queue model let anyone with the Tape do so.

A run without a gateway in the environment still works and says that it was not registered. If the gateway cannot be reached, the results stay on disk and `python -m meridian.backtest.registry <directory>` registers them later. Registering the same results twice adds nothing.
