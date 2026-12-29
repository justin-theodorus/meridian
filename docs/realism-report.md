# Simulator realism: findings

**The pessimistic Queue model tracked the Binance testnet better on two nights in a row, but only by
a little, and neither model describes the testnet well.** The Bot ran the reference strategy on
BTCUSDT, about two Orders of 0.0002 BTC a minute, from a laptop. `python -m meridian.realism` then
replayed the same Orders in the Simulator on a Tape recorded at the same time (ADR 0018).

|  | 27 to 28 December 2026 | 28 to 29 December 2026 |
| --- | --- | --- |
| Orders compared | 1246 | 1285 |
| Orders that judge the Queue models | 641 | 739 |
| Mismatch, proportional | 0.0283 | 0.0292 |
| Mismatch, pessimistic | 0.0272 | 0.0269 |
| Stretches won, proportional to pessimistic | 1 to 9 | 0 to 10 |
| Median time to fill at the testnet | 18.4 s | 17.7 s |
| Median time to fill, proportional | 6.3 s | 5.6 s |
| Median time to fill, pessimistic | 7.3 s | 6.2 s |
| Testnet fills that say maker or taker | 0 of 1257 | 1288 of 1288 |

The second night is the better evidence. The rule for which Orders filled on arrival was settled
after the first night and before the second, and only the second night's fills say maker or taker.

## How far the answer reaches

These checks were made by hand on `orders.parquet` and are not part of the generated report.

- **A few Orders make most of the difference.** On the second night both models did equally well on
  403 of the 739 Orders, and the 10 Orders on which they differ most make up 98% of the net
  difference. Without those 10 the pessimistic model still wins 9 stretches to 1.
- **Much of the lead is only slowness.** The testnet filled later than both models on 664 of the 739
  Orders, so the slower model comes closer whatever the reason. Delaying every fill of the
  proportional model by the pessimistic one's mean delay closes about half of the gap on the second
  night and two thirds on the first.
- **It says nothing about the real Binance.** The testnet is a separate market with its own traders.

The generated report of the second night follows.

## Report of 28 to 29 December 2026

**The pessimistic Queue model tracks the testnet better.** Of 10 equally long stretches of the run, the proportional model in 0 and the pessimistic model in 10 came closer; 9 are needed. On average the testnet filled Orders that rested later than either model did. It is another market than the one on the Tape, so read the last section before using this answer. Neither model describes the testnet here, and the pessimistic one is only the less wrong of the two.

### The run

|  |  |
| --- | --- |
| Symbols | BTCUSDT |
| First arrival | 2026-12-28 16:14:50 UTC |
| End of the comparison | 2026-12-29 04:03:56 UTC |
| Orders compared | 1285 |
| Orders that rested in both markets | 739 |
| Of these, with the whole hour after their arrival compared | 739 |
| Testnet fills that say maker or taker | 1288 of 1288 |
| Filled on arrival at the testnet | 500 |
| Filled on arrival in the Simulator, proportional | 74 |
| Filled on arrival in the Simulator, pessimistic | 74 |
| Left out: not taken by the testnet | 0 |
| Left out: the testnet's answer was lost or late | 2 |
| Left out: the Tape had no current book | 1 |
| Left out: after the end of the comparison | 0 |
| Median time from arrival to the testnet's answer | 0.091 s |
| Gaps on the Tape | 0 |
| Tape hash | 563c0b24980eafd9 |
| Output hash, proportional | 33b62b4be98bfb04 |
| Output hash, pessimistic | f1deee9e0cfd01da |

### All compared Orders

|  | Testnet | Proportional | Pessimistic |
| --- | --- | --- | --- |
| Fill ratio | 99.8% | 99.2% | 99.1% |
| Orders filled in full | 1282 | 1275 | 1274 |
| Orders without a fill | 3 | 10 | 11 |
| Median time to fill in full | 8.518 s | 5.582 s | 5.932 s |
| Fill ratio minus the testnet's |  | -0.5 points | -0.6 points |
| Orders with a fill in both markets |  | 1274 | 1273 |
| Fill price against the testnet's, mean |  | -1.01 bps | -1.01 bps |
| Fill price against the testnet's, mean size of the difference |  | 1.07 bps | 1.07 bps |
| Orders filled in full in both markets |  | 1274 | 1273 |
| Filled later than at the testnet, median |  | -2.345 s | -2.207 s |
| Filled later or sooner, median size of the difference |  | 9.461 s | 9.403 s |
| Mismatch |  | 0.0319 | 0.0314 |

### Orders that judge the Queue models

|  | Testnet | Proportional | Pessimistic |
| --- | --- | --- | --- |
| Fill ratio | 99.6% | 99.3% | 99.2% |
| Orders filled in full | 736 | 734 | 733 |
| Orders without a fill | 3 | 5 | 6 |
| Median time to fill in full | 17.747 s | 5.647 s | 6.234 s |
| Fill ratio minus the testnet's |  | -0.3 points | -0.4 points |
| Orders with a fill in both markets |  | 733 | 732 |
| Fill price against the testnet's, mean |  | +0.00 bps | +0.00 bps |
| Fill price against the testnet's, mean size of the difference |  | 0.00 bps | 0.00 bps |
| Orders filled in full in both markets |  | 733 | 732 |
| Filled later than at the testnet, median |  | -9.476 s | -9.113 s |
| Filled later or sooner, median size of the difference |  | 10.605 s | 10.238 s |
| Mismatch |  | 0.0292 | 0.0269 |

Every Order counts the same, whatever its size.

- **Fill ratio** is the filled share of an Order, averaged over the Orders.
- **Fill price** compares the average price of an Order's fills. Above zero, the Simulator's was
  better for the trader. A resting Order fills at its limit price, so only Orders that filled on
  arrival can differ.
- **Times** count from an Order's arrival to its last fill, and only for Orders that filled in full.
  They leave out the Orders one market never filled, which the mismatch includes.
- **Mismatch** is the difference between the filled shares in the two markets, averaged over the
  hour after an Order's arrival: 0 for the same fills at the same times, 1 for an Order that one
  market filled at once and the other never. It covers fill ratio and timing in one number, so the
  Queue models are judged by it.

### What this comparison can and cannot say

The testnet is not the market on the Tape. It has its own book and its own trades, made by other
traders, while the Tape records Binance's public feed. An Order therefore waits behind other
liquidity in the two markets, and other trades reach it. The differences in this report add up that
difference between the markets and any error of the Simulator, and nothing here separates the two.
They are not the error of the Simulator against the real Binance.

What makes the comparison as fair as it can be:

- **The same Orders.** The Orders the Bot sent are replayed as they were, each when it reached the
  testnet. The strategy does not run again, because it would react to its simulated fills and send
  other Orders.
- **The same time.** Fills count until the Order ended at the testnet or the comparison ended,
  whichever came first, in both markets.
- **One difference between the replays.** Both use the same Tape and the same arrivals, so only
  the Queue model tells their fills apart.
- **Only Orders that rested in both markets judge the Queue models.** One that filled on arrival in
  either says nothing about its queue. Both markets say of each fill whether the Order was the
  maker, which had rested, or the taker, which filled on arrival. For testnet fills that do not say,
  on arrival means before the testnet's answer came, or at another price than the Order's limit,
  which a resting Order never gets.
- **The same hour for each Order.** The mismatch looks at the hour after an Order's arrival, so that
  an Order sent early in the run weighs as much as one sent late. Orders from the last hour of the
  comparison are not used for the answer.

What stays unfair:

- The Queue model that comes closer may do so because the testnet's queues are shorter or longer
  than the real ones. If the testnet's fills lie outside those of both models, the markets differ by
  more than the models do, and the answer says little about queues.
- An Order is part of the testnet's book, where others can react to it. The Simulator's market never
  reacts.
- When an Order reached the testnet is an estimate: halfway between its submit and the answer. The
  Tape's times are those of the recorder's clock, and a testnet fill's is Binance's.
- Testnet fills that do not say maker or taker can be misjudged; the table of the run counts those
  that do. An Order that rested for less time than the testnet's answer took is then left out. If
  Binance's clock is ahead of the gateway's, one that filled on arrival at exactly its limit can
  look as if it had rested, and then it judges the Queue models too.
- An Order that was canceled counts as open until the gateway learned of it.
- An Order that was canceled at the testnet stays open in the Simulator. Its own later fills are
  left out, but it can still take trades from the Bot's other Orders.
- Where two of the Bot's own Orders meet, the Simulator matches them, while the testnet may end one
  of them instead.
- The stretches that judge the Queue models are not independent, because an Order can stay open
  through several of them. Fees are not compared.
