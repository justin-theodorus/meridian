# Chaos harness

Breaks a running stack, on Docker Compose or in a kind cluster, while Bots trade on it, repairs it, and then checks that every
Order was placed once and that the Ledger agrees with the Venue. One command runs one scenario or
all of them and exits with 1 if any check failed.

| Scenario | What it does in each round |
| --- | --- |
| `kill-gateway` | `kill -9` of the gateway mid-order, started again after 3 seconds |
| `kill-ledger` | the same for the Ledger's consumer |
| `kill-simulator` | the same for the live Simulator |
| `freeze-simulator` | freezes the Simulator, kills the gateway whose submits wait in front of it, starts a new gateway and lets the Simulator go on |
| `restart-redpanda` | restarts Redpanda |
| `drop-network` | loses everything that travels one way, for 5 seconds, on one connection after another; odd rounds lose the answers, even ones the requests |
| `delay-network` | adds about 50 ms each way to every connection for 15 seconds |

`docs/runbooks/` has a runbook for each: how to detect the fault, what it does and how to recover.

The last two need Toxiproxy in the stack (`deploy/chaos.compose.yaml`). It is never between the
gateway and the Simulator; ADR 0021 says why. A kind cluster has no Toxiproxy, so there `all` means
the first five.

In a kind cluster a service is killed as a pod: its processes get SIGKILL, then the pod is deleted.
Kubernetes replaces it at once, so there are no 3 seconds before the repair, and the recovery time
counts from the moment the pod died. `restart-redpanda` deletes the pod in the orderly way.

## On fakes, on one machine

```sh
deploy/chaos-test.sh                                    # every scenario
deploy/chaos-test.sh --rounds 1 kill-gateway            # one
```

This starts a stack of its own with a fake market and a fake testnet, creates two Accounts on the
Simulator and one on the fake testnet, runs the scenarios and removes the stack with its volumes. It
does not touch another stack on the machine. The results stay in `data/chaos/`.

`deploy/kind/chaos-test.sh` takes the same arguments and does the same with pods, in a kind cluster of
its own that it deletes at the end (`deploy/kind/README.md`).

## On a stack that is already up

Run this on the machine the stack runs on. It needs Docker, uv and what `uv sync` needs to build the
native module, and the stack's images must come from the same commit.

1. **Put Toxiproxy in the stack**, by adding `deploy/chaos.compose.yaml` to its Compose files:

   ```sh
   export COMPOSE_FILE=compose.yaml:deploy/chaos.compose.yaml
   docker compose up --detach --build --wait
   ```

   Leave this out to run only the scenarios that do not need it. It publishes Toxiproxy's API, which
   has no authentication, and a second way to the gateway, both on 127.0.0.1 only. Any program on
   the machine can use that API to reach the services behind it, so take Toxiproxy out again after
   the runs: run `docker compose up --detach --remove-orphans` without the added file.

   On kind there is nothing to add: `deploy/kind/stack.sh up` starts the stack.

2. **Create the Accounts the Bots trade for**, each with an API key: one or more on the Simulator,
   and one on the testnet with a testnet API key of its own. Nothing else may trade on them during a
   run, or the run fails. Their risk limits must leave room for several Orders of 0.0002 BTC at
   once, and no Kill switch may be engaged.

3. **Run it**:

   ```sh
   export MERIDIAN_CHAOS_ACCOUNTS="<Account ID>:<API key> <Account ID>:<API key>"
   uv run python -m meridian.chaos --project meridian --target "EC2, real testnet" all
   ```

   `--project` is the Compose project to break. For a kind cluster give `--kind <cluster>` instead,
   which is `meridian` unless `MERIDIAN_KIND_CLUSTER` named another. `--target` names the machine and markets in the
   results, which are never added up across targets. `--rounds` (3), `--seconds` of trading in
   each round once every Venue has recovered (5), `--bots` per Account (2), `--orders-per-second` per Bot (2), `--symbol`,
   `--quantity` and `--out` are optional. `MERIDIAN_GATEWAY_URL` is needed only if the gateway is
   not reachable where Docker publishes its port.

Before it breaks anything, a run checks that the project's own gateway has every Account and accepts
its key. It repairs what it broke also when it fails, when its SSH session is lost, or when it is
stopped with Ctrl-C or SIGTERM. After a SIGKILL or a crash of the machine, `docker unpause`, `docker
compose up --detach` and a restart of Toxiproxy do it by hand. In a kind cluster only a frozen
Simulator needs that: `deploy/kind/stack.sh kubectl delete pod simulator-0`.

## What a run checks

After the last round the Bots stop, every Order still open is canceled, and the harness waits up to
3 minutes until all Orders have ended and all fills are booked. Then it checks:

- **The Ledger against the Venue.** For an Account on the testnet this is the gateway's own
  Reconciliation. For one on the Simulator, which Reconciliation does not serve, the Simulator's
  Tape is replayed in a separate process (`python -m meridian.simulator.audit`), and every fill, the
  sum per Asset, the position, and each Order's state and filled quantity must match exactly. Both
  cover everything the Account ever did, not only this run. Reconciliation knows no open orders, so
  an order that was left open on the testnet without a fill is not found.
- **Duplicate fills.** No fill is booked twice, no Order is at the Venue twice, and none is filled
  beyond its quantity.
- **Orders.** Each submit became at most one Order, each Order a Bot was told of is still there, and
  each has ended. One that was rejected because the Simulator was warming up is no difference.
- **The faults themselves.** A run in which no fault struck while an Order was under way fails,
  because it shows nothing. So does one in which a Venue did not recover before the round ended. A
  round goes on for up to 2 minutes until every Venue has, so that a Simulator that has started
  again has time to get a current book.

## Results

Each run leaves a JSON file in `data/chaos/`, and `report.md` there is written again over all of
them. The benchmark page takes its tables: Orders, duplicate fills, differences and the time to
recover, per target.

The recovery time is measured for each Venue the Bots trade on: from the start of the repair until a
fill of a new Order there is booked, so it includes the start of the container. The time of a fault
is that of its slowest Venue, because the others may trade on through it. The JSON file has them all.
A Venue that did not recover is named in the report. Files from before the time was measured per
Venue have one for whichever Venue was first, which the report leaves out.
Compose and kind stacks need targets of different names, because they measure it differently.

Numbers from the fakes show that the mechanisms work. They say nothing about a real market's speed.
