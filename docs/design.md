# Design

Why Meridian is built the way it is, what it can carry, and how it fails. The
[README](../README.md) says what it does, the [benchmark page](benchmarks.md) has the measured
numbers, and each decision has a page of its own in [`adr/`](adr).

## What it is for

One person tries trading ideas on real prices before risking money, and can prove four things: no
Order is placed twice, a Backtest does not flatter, the books match the exchange, and limits hold.

It is **not** built for real money, for speed that competes with professional traders, or for finding
profitable strategies. It is built for many Users, although it has none but its author.

## The parts

```mermaid
flowchart TB
    subgraph outside["Outside"]
        feed["Binance public feed"]
        testnet["Binance spot testnet"]
        clients["Dashboard and Bots"]
    end
    subgraph research["Recording and Backtests"]
        recorder["Recorder"] --> tape[("Tape")]
        tape --> backtest["Backtest<br/>C++ engine and strategy, one thread"]
    end
    subgraph live["Live stack"]
        gateway["Gateway"]
        gdb[("Gateway's Postgres<br/>Orders, Exposure, outbox")]
        relay["Relay"]
        simulator["Simulator<br/>C++ engines, one per symbol"]
        stape[("Simulator's Tape")]
        bus["Redpanda"]
        ledger["Ledger"]
        ldb[("Ledger's Postgres<br/>books")]
    end
    feed --> recorder
    feed --> simulator
    clients -- "REST, WebSocket" --> gateway
    gateway --- gdb
    gateway --> simulator
    gateway --> testnet
    simulator --- stape
    gdb --> relay --> bus --> ledger --- ldb
    simulator -- "prices" --> bus -- "prices" --> gateway
    gateway -- "balances, reconciliation" --> ledger
```

Python runs everything that mostly waits for networks and databases. C++ runs only the matching
engine, where speed decides whether a Backtest over weeks is practical.

## The life of an Order

```mermaid
sequenceDiagram
    participant B as Bot
    participant G as Gateway
    participant D as Gateway's Postgres
    participant V as Simulator or testnet
    participant L as Ledger
    B->>G: submit, with an Idempotency key
    G->>D: one transaction: check key, Kill switch and limits, save as PENDING_SEND
    G-->>B: 201, the Order is saved
    G->>V: send, with an ID made from the Order
    V-->>G: accepted
    V-->>G: fill, with the exchange's fill ID
    G->>D: one transaction: fill, Exposure, outbox event
    D->>L: relay and bus, at least once
    L->>L: book it, unless this event is already booked
```

Three rules carry the claim that nothing happens twice:

1. **Save before sending.** A crash between the two leaves an Order that is known to be in doubt.
   After a restart the gateway asks the exchange for it by its ID, and sends it again only if the
   exchange never had it. A market Order that is 10 seconds old by then ends as CANCELED instead.
2. **Write the event with the change.** The fill and its message to the Ledger are saved in one
   transaction (the outbox), so neither can exist without the other.
3. **Expect repeats.** The bus may deliver twice. Fills carry the exchange's ID and events their own,
   and both databases refuse a second one.

## Trade-offs

| Decision | What it buys | What it costs | ADR |
| --- | --- | --- | --- |
| One engine for Backtests and live simulation, holding recorded and own orders in one book | One set of fill rules, tested once | How soon an Order fills rests on an estimate of the line in front of it | [0001](adr/0001-one-engine-core-two-order-sources.md), [0009](adr/0009-fill-realism-rules.md) |
| The Ledger has its own database and hears of fills only through the bus | Trading goes on while the books are down | The two can drift apart, so checks must prove they do not | [0002](adr/0002-ledger-owns-its-database.md), [0016](adr/0016-unusable-events-go-to-a-dead-letter-topic.md) |
| Backtests run engine and strategy in turn on one thread | The same Tape gives the same result, always | One Backtest uses one processor; only separate runs are parallel | [0003](adr/0003-lockstep-backtests.md), [0020](adr/0020-a-backtest-is-registered-with-its-curve-and-trades.md) |
| The gateway keeps its own positions for risk checks | No limit is ever checked against an old position | Positions live in two places | [0004](adr/0004-gateway-owns-exposure.md) |
| Coins are Assets in the double-entry books | Quantities can be compared with the exchange, not only values | More accounts than a trader expects | [0005](adr/0005-coins-are-assets-in-the-ledger.md) |
| Binance's public feed and testnet only | One format to read, and a testnet to compare with | Little free history, and a testnet that is another market | [0006](adr/0006-binance-as-first-venue.md), [0018](adr/0018-the-realism-report-replays-the-orders-not-the-strategy.md) |
| Testnet Accounts get money only from the testnet, and its resets are booked | Books can be compared strictly, also after a reset | No deposits on those Accounts | [0007](adr/0007-external-venue-accounts-funded-only-by-the-venue.md) |
| The Simulator writes to its Tape first and rebuilds from it | A crash loses nothing, and repeated fills keep their IDs | Starting takes longer as the Tape grows | [0008](adr/0008-simulator-is-command-sourced-from-the-tape.md) |
| One engine thread per symbol, on one shared Tape | Symbols do not wait for each other to match | News of a fill waits for the slowest engine | [0017](adr/0017-one-engine-thread-per-symbol-on-one-tape.md) |
| The database itself keeps Accounts apart, below the queries | A forgotten filter shows nothing instead of a stranger's data | Every transaction has to name its Account | [0010](adr/0010-row-level-security-for-isolation.md) |
| Plain HTTP between gateway and Simulator | The Simulator can be killed on its own; no new tools | Nothing between them may hold a request back and send it later | [0011](adr/0011-simulator-is-reached-over-http.md), [0021](adr/0021-toxiproxy-stays-off-the-simulators-link.md) |
| Live streams read the outbox, and prices skip it | A client that was away resumes without a hole | Prices are dropped while the bus is down | [0012](adr/0012-streams-replay-the-outbox.md), [0013](adr/0013-ticks-bypass-the-outbox.md) |
| A Bot's submit waits for the exchange's answer | A strategy written for Backtests runs live unchanged | A slow exchange holds the strategy up | [0015](adr/0015-a-bots-submit-waits-for-the-venue.md) |
| An Order's trace is saved with it | One trace from submit to booking, also hours later | A column more on Orders and events | [0014](adr/0014-an-orders-trace-is-stored-with-it.md) |
| New submits that the gateway cannot get to soon are refused at once | Under overload it goes on confirming Orders, and cancels get through | A client has to send a refused Order again, and fills are still recorded late | [0023](adr/0023-a-gate-before-the-app-refuses-submits-under-overload.md) |
| The gateway also serves the dashboard | One public entry point and strict cookies | Page and API are deployed together | [0019](adr/0019-the-gateway-serves-the-dashboard.md) |

## Capacity estimates

Measured numbers link to the benchmark page. What is worked out from them is an estimate and says so.

### Orders: one processor for the gateway

This is the tightest limit. The [load test](benchmarks.md#load-test) found p99 under 50 ms up to <!-- load.within-goal -->65.7<!-- /load.within-goal --> Orders a second, with these processor times:

<!-- cpu-per-order -->

| Service | CPUs used at 65.7 Orders a second | CPU time per Order |
| --- | --- | --- |
| Gateway | 0.88 | 13.4 ms |
| Gateway's Postgres | 0.32 | 4.9 ms |
| Simulator, market data included | 0.2 | 3.0 ms |
| Ledger | 0.12 | 1.8 ms |

<!-- /cpu-per-order -->

- **The ceiling of one gateway** is about <!-- load.one-cpu-ceiling -->75<!-- /load.one-cpu-ceiling -->
  Orders a second, where its one processor is full. Waiting times rise well before that.
- **The goal of <!-- load.goal -->500<!-- /load.goal --> Orders a second** would take about <!-- load.cpus-for-goal -->6.7<!-- /load.cpus-for-goal --> processors for the gateway alone, if its cost
  per Order stayed the same. The stack's machine has 4. So it needs several gateway processes, a much
  cheaper path per Order, or both.
- **Several gateways are not possible today.** Send recovery, the submit limit and the wake-up of
  streams all assume one gateway per database. Splitting Accounts over gateways, each with a database
  of its own, fits the design best, because Accounts share little besides their User and the global Kill switch.
- **What today's gateway is enough for:** <!-- load.bots -->2,000<!-- /load.bots --> Bots that each send an
  Order every <!-- load.seconds-between-orders -->30<!-- /load.seconds-between-orders --> seconds, evenly
  spread. For one person that is plenty.

### Backtests: a week in minutes

A day of BTCUSDT is about <!-- backtest.records -->5.9 million<!-- /backtest.records --> market records and takes <!-- backtest.day -->14.8 seconds<!-- /backtest.day --> with the reference strategy
([measured](benchmarks.md#backtests)). A week of such days would take about <!-- backtest.week-estimate -->1.7 minutes<!-- /backtest.week-estimate -->. The engine alone is much faster in
memory (<!-- engine.one-thread -->2.73 million<!-- /engine.one-thread --> records a second) than when it reads the
Tape (<!-- engine.from-tape -->0.64 million<!-- /engine.from-tape -->), so unpacking and decoding the Tape is the
first thing to improve, before the engine.

### Rebuilding the Simulator takes longer every day

In the [crash loop](benchmarks.md#rebuilding-the-simulator) each million records on the Tape added
about <!-- crash.per-million -->4.2 seconds<!-- /crash.per-million --> to a restart. A day of BTCUSDT alone
would then add about <!-- crash.per-day -->25 seconds<!-- /crash.per-day -->, so after weeks a restart would take
many minutes. Saved snapshots of the book would fix this and are not built. Until then, a long-running
Simulator needs a new Tape now and then, together with a new gateway database.

### Disks fill up

The recorder writes about 1 GB a day, compressed, and its 30 GB disk lasts about 27 days
([figures and cost](../deploy/aws/README.md#the-tapes-disk)). The Simulator's Tape grows by about as
much per running day. Nothing deletes either, so an Operator has to.

## Failure modes

### What it survives

Shown by the [chaos runs](benchmarks.md#chaos-on-the-stack) on real market data and the real testnet: <!-- chaos.totals -->0 duplicates and 0 differences over 4,577 Orders, 2,825 fills and 30 faults<!-- /chaos.totals -->.

| What fails | What happens | Runbook |
| --- | --- | --- |
| The gateway dies between saving and sending | It asks the exchange before sending again. Trading is back after: <!-- chaos.gateway -->5.4 s in the median, 7.6 s at most<!-- /chaos.gateway --> | [kill-gateway](runbooks/kill-gateway.md) |
| The Ledger dies | Trading goes on and the books catch up, once the bus has given up on the dead one. Time until then: <!-- chaos.ledger -->6.9 s in the median, 7.0 s at most<!-- /chaos.ledger --> | [kill-ledger](runbooks/kill-ledger.md) |
| The Simulator dies | It rebuilds itself from its Tape; the gateway drops the fills it already has | [kill-simulator](runbooks/kill-simulator.md) |
| The Simulator hangs and the gateway is replaced meanwhile | Submits of the old gateway are refused, however late they arrive | [freeze-simulator](runbooks/freeze-simulator.md) |
| The bus restarts | Events wait in the gateway's database. Back after: <!-- chaos.redpanda -->11.6 s in the median, 12.8 s at most<!-- /chaos.redpanda --> | [restart-redpanda](runbooks/restart-redpanda.md) |
| Connections are cut or slow | Requests are repeated with the same key, and events with the same ID | [drop-network](runbooks/drop-network.md), [delay-network](runbooks/delay-network.md) |

Two rules decide what the gateway finishes after a crash:

- **A saved cancel is passed on until the exchange reports the Order's end**, or keeps saying that no
  such Order is open. A restart, or the release of a Kill switch, does not stop that. Repeats wait 5
  seconds, then twice as long each time up to 30, and at most 50 go to one exchange per round of 5
  seconds, so that an exchange that is down or limits requests is not flooded.
- **Recovery sends no market Order that is 10 seconds old or older**, by the database's clock. Nothing
  protects its price, so it would trade at one from another time. A normal send may take 10 seconds
  too, and a quick restart of the gateway takes less. Limit Orders are still sent, because they never
  trade at a worse price than theirs. On the testnet the gateway can only be sure after 16 seconds
  that an order never arrived, so there a market Order whose send was interrupted is in practice
  always canceled.

Four more are covered by tests, not by chaos runs: a recorder that dies while writing cuts the torn
record off when it starts again; a hole in Binance's numbering is recorded and the book fetched anew;
a testnet that wipes an Account is noticed and booked; and a gateway with more new Orders than it can
handle [refuses the rest](runbooks/overload.md).

### Known gaps

These are open. None of them has a fix yet.

| Gap | What happens | What to do meanwhile |
| --- | --- | --- |
| **A running gateway does not chase a lost answer** | An Order whose first send got no answer from the exchange can stay PENDING_SEND, and count toward the limits, until a cancel or a restart | [Look for such Orders](runbooks/README.md#orders-without-an-answer) after an incident |
| **A cancel is given up when the exchange does not know the Order** | The gateway repeats a cancel until the exchange reports the Order's end, but stops after 3 answers in a row that no such Order is open. The Order then stays PENDING_CANCEL if that report never comes | [Look for such Orders](runbooks/README.md#orders-without-an-answer) after an incident |
| **The drift check misses open testnet orders** | It compares balances and fills. An order left open on the testnet without a fill shows in neither. On the Simulator it is found | Look at the testnet's open orders by hand |
| **The books cannot be repaired by a tool** | An event the Ledger can never book goes to a dead-letter topic, and that Account's books miss it ([ADR 0016](adr/0016-unusable-events-go-to-a-dead-letter-topic.md)) | The dashboard in Grafana counts them. The repair is by hand |
| **One of everything** | Each service runs once, on one machine, so each restart is an outage | None. The [service goals](slos.md) allow for it |
| **Nobody is called** | The [service goals](slos.md) have dashboards but no alerts | Look at Grafana |

## Security in short

- Users are created by an Operator; there is no sign-up. Passwords are stored as argon2 hashes, and
  API keys as hashes that open exactly one Account.
- Testnet keys are encrypted per Account under a master key that is not in the database, and are never
  shown or logged.
- Accounts are kept apart twice, by the queries and by Postgres
  ([ADR 0010](adr/0010-row-level-security-for-isolation.md)). The
  [load test](benchmarks.md#load-test) attacked this: all <!-- load.foreign-refused -->2,336<!-- /load.foreign-refused --> attempts were refused.
- Only the gateway is public by design, and it listens on the machine itself. It limits new Orders but
  not reads or the size of a request, so it is not ready for the open internet.

## What comes next

1. Keep fills current under overload: save them in batches, or take fewer new Orders while they are behind.
2. Look up a send that got no answer without waiting for a cancel or a restart.
3. Lower the gateway's cost per Order, or split Accounts over several gateways.
4. Snapshots of the Simulator's book, so that a restart no longer depends on the length of its Tape.
