# Simulator realism report

Compares what the Binance testnet did with a Bot's Orders with what the Simulator does with the same
Orders under each Queue model. The report explains its numbers and what they cannot show. ADR 0018
has the reasons behind the comparison.

The findings of two real runs are in [`docs/realism-report.md`](../../../docs/realism-report.md).
The tests run on a fake testnet, and their numbers say nothing about realism.

## Making the real report

This needs a machine that reaches Binance and whose clock is synchronized (`chronyc tracking` on
Linux, `sntp time.apple.com` on macOS). Arrivals, the Tape and the testnet's fills are lined up by
the clock. The testnet answers in about a tenth of a second, so a clock that is that far behind
already makes fills on arrival look later than the answer. The report does not need the clock to
recognize them, because the testnet says of each fill whether the Order was the maker or the taker.
Fills that the gateway saved before it kept that do not say; of those, the report recognizes only
the ones at another price than the Order's limit. The table of the run counts how many fills say.

1. **Record the public feed**, from before the Bot starts until after it has stopped. Skip this if
   a recorder already runs, and use its Tape. The live Simulator's Tape is no substitute, because
   it can also hold order commands, which a Backtest refuses.

   ```sh
   mkdir -p data/tapes
   MERIDIAN_TAPE_DIR=data/tapes/realism uv run python -m meridian.recorder
   ```

2. **Start the stack** as `.env.example` describes and create a User:

   ```sh
   docker compose up --build --detach
   docker compose run --rm gateway-cli create-user <username> --role user
   ```

3. **Create a new Account** with an HMAC API key from <https://testnet.binance.vision>. Use a Venue
   account that nothing else trades on. It must not back an Account yet, because it can back only
   one and keeps it for good. For another run on the same Account, skip its creation and give the
   report `--from` in step 7, because it otherwise takes all of the Account's Orders. The commands
   read the secrets from the terminal, so that they stay out of the shell's history:

   ```sh
   export MERIDIAN_GATEWAY_URL=http://127.0.0.1:8000
   work=$(mktemp -d)
   request() { curl --fail-with-body -sS -b "$work/c" -c "$work/c" -H 'Content-Type: application/json' "$@"; }
   field() { python3 -c 'import json, sys; answer = json.load(sys.stdin); print(answer.get(sys.argv[1]) or sys.exit(str(answer)))' "$1"; }

   python3 -c '
   import getpass, json, sys
   print(json.dumps({"username": sys.argv[1], "password": getpass.getpass()}))' <username> |
     request --data @- "$MERIDIAN_GATEWAY_URL/v1/sessions"

   export MERIDIAN_ACCOUNT_ID=$(python3 -c '
   import getpass, json
   keys = {name: getpass.getpass(f"testnet {name}: ") for name in ("api_key", "api_secret")}
   print(json.dumps({"venue": "binance_testnet", "venue_credentials": keys}))' |
     request --data @- "$MERIDIAN_GATEWAY_URL/v1/accounts" | field id)
   export MERIDIAN_API_KEY=$(request -X POST "$MERIDIAN_GATEWAY_URL/v1/accounts/$MERIDIAN_ACCOUNT_ID/api-keys" | field secret)
   rm -r "$work"
   ```

4. **Run the Bot.** The reference strategy joins both sides of the public feed's best prices, so its
   Orders rest, which is what a Queue model is about:

   ```sh
   uv run python -m meridian.bot --symbol BTCUSDT \
     --params '{"order_quantity": 20000, "max_exposure": 1600000, "timer_interval_ns": 60000000000}'
   ```

   Quantities are in units of 0.00000001, so this sends an Order of 0.0002 BTC on each
   side every minute and stops at 80 open ones per side. Check both against `LOT_SIZE`, `NOTIONAL`
   and `MAX_NUM_ORDERS` in
   `https://testnet.binance.vision/api/v3/exchangeInfo?symbol=BTCUSDT`, and against what the testnet
   granted. The Bot never cancels, so Orders far from the market stay open and can use up the
   Exposure; it then sends no more until some fill.

   Let it run for a day if possible. The report cuts the run into ten equally long stretches and
   gives no answer for less than 100 minutes, not counting the comparison's last hour, whose Orders
   are too young to judge. A stretch in which no Order was sent counts for neither Queue model, so
   the Bot must not sit at its largest Exposure for long.

5. **Stop the Bot** with Ctrl-C and leave the recorder and the gateway running for another hour,
   because the report judges each Order by the hour after its arrival. Then stop the recorder. Do
   not cancel the open Orders before the report is made.

6. **Look for Gaps** in that time:

   ```sh
   uv run python -m meridian.coverage data/tapes/realism
   ```

7. **Make the report**, in the shell that has the three `MERIDIAN_` variables:

   ```sh
   uv run python -m meridian.realism data/tapes/realism --out data/realism/<date>
   ```

   With a Gap or a Venue reset in the run, add `--from` and `--until` (such as
   `2027-01-20T08:00:00Z`) to compare the longest time without one. It must be more than 160 minutes
   long to give an answer. An Order sent before `--from` is left out even if it was still open then.

`report.md` is the report and `orders.parquet` has one row per Order. If the gateway is on another
machine than the Tape, reach it through an SSH tunnel; the API key is sent unencrypted over http.

To publish the result, add it to `docs/realism-report.md`. Then cancel what is still open, for
example with the Account's Kill switch, `unset MERIDIAN_API_KEY`, and revoke that key and the one
made on the testnet's site.
