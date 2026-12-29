# Meridian

Meridian is a practice trading desk for cryptocurrency. It lets you try a trading idea with real
market prices and no real money, and then check that every number it shows you is right.

It answers four questions that trading apps leave open:

1. **Did my order go through twice when the connection dropped?** Every order carries a key. Sending
   it again with the same key gives the first answer again, and never a second order.
2. **Would this idea have made money last week?** Meridian records the market and plays it back. Your
   strategy trades against the recording, and has to wait in line for its trades as it would have
   then.
3. **Do my balances match the exchange's records?** Meridian keeps its own double-entry books, as an
   accountant would, and compares them with the exchange, trade by trade.
4. **What stops me on a bad day?** You set limits. Orders that would break them are refused before
   they leave, and one button stops everything.

It uses play money only: its own simulated exchange, or the practice version ("testnet") of the
Binance exchange. It has one author and no real users.

> **Demo video (3 minutes):** not recorded yet. The link goes here.

## How it works

```mermaid
flowchart LR
    market["Binance<br/>public prices"] --> recorder["Recorder"]
    recorder --> tape[("Tape<br/>recorded market")]
    tape --> backtest["Backtest<br/>an idea on past data"]
    you["You, or your Bot"] --> gateway["Gateway<br/>checks every order"]
    gateway --> simulator["Simulator<br/>our own exchange"]
    gateway --> testnet["Binance testnet<br/>practice exchange"]
    market --> simulator
    gateway -- "trades, over a message bus" --> ledger["Ledger<br/>the books"]
```

- **The recorder** writes down everything Binance publishes about two markets, Bitcoin and Ether
  against the US dollar coin USDT, and marks each hole in the data. The recording is called the
  **Tape**.
- **The Simulator** is an exchange of our own. It rebuilds the market from the prices and decides
  when your order would have been filled. The same engine, written in C++ for speed, runs both on
  live prices and on the Tape. A run on the Tape is called a **Backtest**.
- **The gateway** is the only way in. It checks who you are and what your limits allow, saves the
  order, and only then sends it on. If it crashes halfway, it first asks the exchange what arrived
  before it sends anything again.
- **The Ledger** keeps the books in a database of its own. It learns of trades through a message bus,
  so it can crash or restart while trading goes on, and catch up later.

Everything but the engine is Python, with a web dashboard in React. The [design doc](docs/design.md)
explains why it is built this way, what it can carry and how it can fail.

## What was measured

Every claim links to its number, and to the code that measures it. The unflattering ones are here
too. "p99" is the time that 99 of 100 stay under.

<!-- claims -->

| What is claimed | Measured | How it is measured |
| --- | --- | --- |
| No Order is placed twice, and the books match the exchange, while parts of the system are killed or cut off | [0 duplicates and 0 differences over 4,006 Orders, 2,453 fills and 31 faults](docs/benchmarks.md#chaos-on-the-stack) | [code](src/meridian/chaos/README.md) |
| How soon trading goes on after the gateway is killed | [**not measured yet**](docs/benchmarks.md#chaos-on-the-stack) | [code](src/meridian/chaos/README.md) |
| The same check, with Kubernetes pods killed | [**not measured yet**](docs/benchmarks.md#chaos-on-kubernetes) | [code](src/meridian/chaos/README.md) |
| An Order is confirmed within 50 ms in 99 of 100 cases, but only at a low rate | [up to 62.5 Orders a second; the goal of 500 was **missed**](docs/benchmarks.md#load-test) | [code](src/meridian/loadtest/README.md) |
| One Bot cannot reach another's Account, also under load | [2,344 of 2,344 attempts refused](docs/benchmarks.md#load-test) | [code](src/meridian/loadtest/README.md) |
| The C++ engine replays recorded market data fast | [2.91 million records a second (busy laptop)](docs/benchmarks.md#engine) | [code](cpp/benchmarks/README.md) |
| A lock-free queue in front of the engine beats one with a lock | [p99 2.9 µs against 15 µs (busy laptop)](docs/benchmarks.md#engine) | [code](cpp/benchmarks/README.md) |
| A Backtest of a whole day takes seconds, with a strategy in Python | [14.4 s for 5,921,119 records (busy laptop)](docs/benchmarks.md#backtests) | [code](src/meridian/backtest/__main__.py) |
| The time a Backtest of a week of my own recording takes | [**not measured yet**](docs/benchmarks.md#backtests) | [code](src/meridian/backtest/__main__.py) |
| A killed Simulator rebuilds exactly the same state | [100 of 100 times, 0.414 s median (busy laptop)](docs/benchmarks.md#rebuilding-the-simulator) | [code](tests/test_simulator_crashes.py) |
| Simulated fills are like those of the real test exchange | [**not well**: a waiting Order fills after 6.2 s, there after 17.7 s](docs/benchmarks.md#realism) | [code](src/meridian/realism/README.md) |
| How much of the market the recorder catches | [**not measured yet**](docs/benchmarks.md#coverage) | [code](src/meridian/coverage/__main__.py) |

<!-- /claims -->

The [benchmark page](docs/benchmarks.md) has all numbers, the machines they were taken on and what
they do not show.

<!-- claims.pending -->

Still to come:

- a repeat of every number marked as measured on a busy laptop
- the recorder's coverage over 7 days
- a Backtest over those 7 days
- the time to recover from each fault
- chaos runs that kill Kubernetes pods

<!-- /claims.pending -->

## Run it

You need [Docker](https://docs.docker.com/get-docker/), OpenSSL and a connection that reaches
Binance's public market data.

```sh
git clone https://github.com/justin-theodorus/meridian.git && cd meridian

# Copy the settings and fill every empty one with a random secret.
(umask 077; while IFS= read -r line; do
  case $line in [A-Z]*=) echo "$line$(openssl rand -hex 32)" ;; *) echo "$line" ;; esac
done < .env.example > .env)

docker compose up --build --detach --wait gateway gateway-relay simulator ledger ledger-api
docker compose run --rm gateway-cli create-user <username> --role user
```

Open <http://localhost:8000> and sign in. Safari needs `GATEWAY_COOKIE_SECURE=false` in `.env`.
`docker compose down` stops it and keeps your data. For the monitoring, add `tempo prometheus grafana`
to the names in the first command. Grafana is then at <http://localhost:3000>, with the user `admin`
and the password from `.env`.

**Try an idea on recorded data.** This needs [uv](https://docs.astral.sh/uv/) and a C++ compiler. The
first command downloads one free day of Binance data from Tardis.dev, which takes a while and some
gigabytes of disk. You may not pass that data on ([why](data/README.md)).

```sh
uv run python -m meridian.tardis 2026-12-01
uv run python -m meridian.backtest data/tapes/tardis-binance/2026-12-01 --symbol BTCUSDT --out data/backtests/first
```

**Run the tests** with `uv run pytest`, which needs Postgres 16 or later installed, and `uv run cmake
--workflow --preset dev` for the engine.

## Find your way around

| Path | What it is |
| --- | --- |
| [`docs/design.md`](docs/design.md) | Design: trade-offs, capacity and failure modes |
| [`docs/benchmarks.md`](docs/benchmarks.md) | All measured numbers |
| [`docs/adr/`](docs/adr) | The decisions, one page each |
| [`docs/slos.md`](docs/slos.md), [`docs/runbooks/`](docs/runbooks/README.md) | Service goals, and what to do when a part fails |
| [`docs/realism-report.md`](docs/realism-report.md) | How the Simulator compares with the Binance testnet |
| [`cpp/`](cpp) | The engine in C++20 and its benchmarks |
| [`src/meridian/`](src/meridian) | The services and tools in Python |
| [`dashboard/`](dashboard/README.md) | The web page |
| [`deploy/aws/`](deploy/aws/README.md) | The recorder and the full system on AWS, with their cost |

The code is under the [MIT license](LICENSE). Market data is not part of the repository.
