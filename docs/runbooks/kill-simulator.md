# The Simulator dies

Scenario `kill-simulator`: `kill -9` of the live Simulator while Orders are under way. For one that
hangs instead, see [freeze-simulator](freeze-simulator.md).

## Detection

- **Services**: `simulator` is Down, and `docker compose ps -a simulator` says `Exited (137)`.
- **Failures and restarts**: `simulator stream` rises by about one a second, because the gateway
  tries to connect again every second. After a restart too short to show as Down, it rises by 1 or 2,
  and so does `restart simulator`.
- **Orders sent by outcome**: `unknown simulator` rises with every submit.
- The gateway's log says `The update stream of simulator failed; reconnecting` and, for each Order,
  `the outcome of its send is unknown`.
- `gateway-answers` on **Meridian SLOs** burns fast.

## Impact

- **The gateway goes on taking Orders for Accounts on the Simulator**: the submit gets 201, and the
  Order then stays in PENDING_SEND. It counts toward Exposure, so further Orders can meet a risk
  limit.
- A cancel gets 202, and its Order stays in PENDING_CANCEL. The gateway repeats the cancel up to every
  30 seconds until the Simulator is back.
- Nothing fills on the Simulator, and there are no ticks. The Mid stands still, so open positions and
  Daily loss are valued at an old price, for Accounts on the testnet too. Bots stop submitting after
  5 seconds without a change of the market.
- Trading on the testnet goes on.
- Acknowledged Orders and fills are safe. Each is on the Tape before it is matched.

## Recovery

1. If the Simulator will be away for long, engage the Kill switch of the Accounts on it, or the
   global one, so that no more Orders pile up. The global one needs an Operator, has no button on the
   dashboard (`POST /v1/kill-switch`), and also cancels Orders on the testnet.
2. Start it: `docker compose start simulator`. It rebuilds its books and open orders from the Tape,
   and says `Replayed the Tape to offset ...`. A long Tape takes longer.
3. Wait until it has a current market again: the log says `Resynced BTCUSDT from a snapshot`, and
   one line for each other symbol. Until then it rejects Orders.
4. The gateway connects again by itself and records the fills it missed. **It does not look up the
   Orders that got no answer.** Deal with them as in
   [Orders without an answer](README.md#orders-without-an-answer): cancel what is no longer wanted.
   Do not restart the gateway for this unless you want all their limit Orders sent now.
5. Cancels that were requested during the outage need nothing. Their Orders end within about 30
   seconds after the Simulator is back.
6. Release the Kill switches you engaged.
7. [Check the books](README.md#check-the-books-afterwards).

If gateway and Simulator both restart, the gateway goes on where it was, however long the Tape is.

If the Simulator does not start, read its log before anything else. **Never remove its volume to get
it going**: the Tape on it belongs together with the gateway's database.
