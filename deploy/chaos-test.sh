#!/usr/bin/env bash
# Start the stack in its own Compose project on a fake market and a fake testnet, run chaos
# scenarios on it while Bots trade, and remove it again with its volumes:
#
#   deploy/chaos-test.sh                 every scenario
#   deploy/chaos-test.sh kill-gateway    one; the arguments go to `python -m meridian.chaos`
#
# src/meridian/chaos/README.md says how to run them on a stack that is already up.
set -euo pipefail

cd "$(dirname "$0")/.."
. deploy/chaos/accounts.sh
export COMPOSE_PROJECT_NAME="meridian-chaos-$$"
export COMPOSE_FILE=compose.yaml:deploy/smoke-test.compose.yaml:deploy/chaos.compose.yaml:deploy/chaos-fakes.compose.yaml
for name in GATEWAY_OWNER_PASSWORD GATEWAY_APP_PASSWORD GATEWAY_OPERATOR_PASSWORD \
  GATEWAY_RELAY_PASSWORD LEDGER_OWNER_PASSWORD LEDGER_APP_PASSWORD GRAFANA_ADMIN_PASSWORD; do
  export "$name=$(openssl rand -hex 24)"
done
GATEWAY_MASTER_KEY=$(openssl rand -hex 32)
# Fixed, because Docker picks another free port when a killed container starts again.
read -r GATEWAY_PORT CHAOS_GATEWAY_PORT CHAOS_TOXIPROXY_PORT < <(python3 -c '
import socket
free = [socket.create_server(("127.0.0.1", 0)) for _ in range(3)]
print(*(each.getsockname()[1] for each in free))')
export GATEWAY_MASTER_KEY GATEWAY_PORT CHAOS_GATEWAY_PORT CHAOS_TOXIPROXY_PORT
export GATEWAY_COOKIE_SECURE=false

clean_up() {
  local status=$?
  [ "$status" = 0 ] || docker compose logs --no-color --tail 200 || true
  rm -f "${cookies:-}"
  docker compose --profile cli down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap clean_up EXIT

# One after another, because each compiles the engine and a small machine lacks memory for three.
for service in gateway ledger simulator; do docker compose build "$service"; done
docker compose up --detach --wait \
  gateway gateway-relay simulator ledger ledger-api fake-testnet toxiproxy
create_chaos_accounts "http://127.0.0.1:$GATEWAY_PORT" docker compose run --rm -T gateway-cli

[ $# -gt 0 ] || set -- all
uv run --locked python -m meridian.chaos \
  --project "$COMPOSE_PROJECT_NAME" --target "fake market and fake testnet" "$@"
