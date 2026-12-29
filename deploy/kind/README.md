# The stack on Kubernetes

Runs the stack of `compose.yaml` in a [kind](https://kind.sigs.k8s.io) cluster of its own: one node, which is one Docker container. It needs Docker, `curl` and `openssl` on macOS or Linux, arm64 or amd64. `kind` and `kubectl` are fetched in pinned versions into `data/kind/bin`, and nothing is installed on the system.

```sh
deploy/kind/stack.sh up                                     # the real market and the real testnet
deploy/kind/stack.sh cli create-user alice --role user      # asks for the password
deploy/kind/stack.sh down                                   # deletes the cluster, its data and its secrets
```

The gateway and the dashboard are then at `http://localhost:8000`. `up` again builds the images of this checkout and replaces only what changed.

| Option | What it does |
| --- | --- |
| `up --fakes` | a fake market and a fake testnet. A cluster keeps the market it was created with, because the Simulator's Tape and the Accounts belong to it |
| `up --observability` | adds Tempo, Prometheus and Grafana. Give the option each time, or the services stop sending traces |
| `MERIDIAN_KIND_CLUSTER` | the cluster's name, `meridian` by default. Give it to every command |
| `GATEWAY_PORT` | the port on 127.0.0.1, 8000 by default. It is fixed when the cluster is created |

The script never reads or changes `~/.kube/config`. The cluster's own kubeconfig is in `data/kind/clusters/<cluster>/`, and `deploy/kind/stack.sh kubectl get pods` uses it.

## Secrets

`up` creates the Kubernetes secrets `gateway-db`, `ledger-db`, `gateway-master-key` and, with observability, `grafana`. Each value comes from the environment variable of the same name as in `.env.example`, or is generated. Later runs keep them, and refuse a variable that names another value.

The master key opens the Venue credentials of every Account. It is deleted with the cluster, as is the database it belongs to. Before you copy that database elsewhere, copy the key too:

```sh
deploy/kind/stack.sh kubectl get secret gateway-master-key \
  --output 'go-template={{.data.GATEWAY_MASTER_KEY | base64decode}}'
```

## What is reachable

Only the gateway, on 127.0.0.1. The Simulator, the Ledger's internal API, Redpanda and the metrics ports have no authentication, so no Service leads to them from outside the cluster. For Grafana, sign in as `admin` with the password in the secret `grafana` after:

```sh
deploy/kind/stack.sh kubectl port-forward service/grafana 3000
```

## How it differs from Compose

- The gateway and the Simulator are StatefulSets, so that a new one starts only once the last one is gone. ADR 0022 says why, and what must never be put between them. Never delete their pods with `--force`.
- `up` applies the parts one after another: databases and Redpanda, then the migrations and topics, then the Ledger, then the gateway and the Simulator.
- There are no liveness probes, as Compose does not restart an unhealthy service either. A pod that exits is started again.
- The gateway's limits and the Simulator's Queue model are not taken from the environment. Change them in `base/`.
- Prometheus, Tempo and Grafana read their configuration when they start. Delete their pods after a change to it.
- The volumes are inside the node's container, so they are gone when the cluster is deleted.

## Chaos

`deploy/kind/chaos-test.sh` creates a cluster with fakes, kills its pods while Bots trade, checks the Ledger against the Venue and deletes the cluster. `src/meridian/chaos/README.md` has the scenarios and the steps for a cluster that is already up.
