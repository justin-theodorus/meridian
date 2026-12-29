#!/usr/bin/env bash
# Start the stack in a kind cluster of its own on a fake market and a fake testnet, kill its pods
# while Bots trade, and delete the cluster again:
#
#   deploy/kind/chaos-test.sh                 every scenario that kind can have
#   deploy/kind/chaos-test.sh kill-gateway    one; the arguments go to `python -m meridian.chaos`
#
# src/meridian/chaos/README.md says how to run them on a cluster that is already up.
set -euo pipefail

cd "$(dirname "$0")/../.."
. deploy/chaos/accounts.sh
export MERIDIAN_KIND_CLUSTER="meridian-chaos-$$"
GATEWAY_PORT=$(python3 -c '
import socket
with socket.create_server(("127.0.0.1", 0)) as free: print(free.getsockname()[1])')
export GATEWAY_PORT
stack=deploy/kind/stack.sh

clean_up() {
  local status=$?
  if [ "$status" != 0 ]; then
    $stack kubectl get pods --output wide || true
    for name in gateway gateway-relay simulator ledger ledger-api redpanda; do
      $stack kubectl logs --selector "app.kubernetes.io/name=$name" --prefix --tail 100 || true
    done
  fi
  rm -f "${cookies:-}"
  $stack down || true
}
trap clean_up EXIT

fail() { echo "kind chaos test: $1" >&2; exit 1; }

$stack up --fakes
create_chaos_accounts "http://127.0.0.1:$GATEWAY_PORT" $stack cli

outside=$($stack kubectl get services --output \
  'jsonpath={range .items[?(@.spec.type!="ClusterIP")]}{.metadata.name}:{.spec.ports[*].port} {end}')
[ "$outside" = "gateway-public:8000 " ] || fail "these are reachable from outside: $outside"

# The testnet Account's credentials were sealed with the master key. A gateway with another key
# could not trade for it any more, and the scenarios below would fail.
master_key() { $stack kubectl get secret gateway-master-key --output 'jsonpath={.metadata.uid} {.data}'; }
before=$(master_key)
$stack up --fakes
[ "$(master_key)" = "$before" ] || fail "starting the stack again replaced the master key"

[ $# -gt 0 ] || set -- all
uv run --locked python -m meridian.chaos \
  --kind "$MERIDIAN_KIND_CLUSTER" --target "kind, fake market and fake testnet" "$@"
