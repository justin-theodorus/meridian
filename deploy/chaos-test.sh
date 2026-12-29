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
work=$(mktemp -d)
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
  docker compose --profile cli down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -r "$work"
}
trap clean_up EXIT

field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
request() {
  curl --silent --show-error --fail-with-body --cookie "$work/c" --cookie-jar "$work/c" \
    --header 'Content-Type: application/json' "$@"
}

# One after another, because each compiles the engine and a small machine lacks memory for three.
for service in gateway ledger simulator; do docker compose build "$service"; done
docker compose up --detach --wait \
  gateway gateway-relay simulator ledger ledger-api fake-testnet toxiproxy
url="http://127.0.0.1:$GATEWAY_PORT"
password=$(openssl rand -hex 16)
docker compose run --rm -T gateway-cli create-user chaos --role user <<<"$password"
request --data "{\"username\":\"chaos\",\"password\":\"$password\"}" "$url/v1/sessions"
echo

# The keys that tests/gateway/fake_binance.py knows.
fake_testnet=$(python3 -c '
import json
keys = {"api_key": "FakeApiKey" * 6, "api_secret": "FakeApiSecret" * 5}
print(json.dumps({"venue": "binance_testnet", "venue_credentials": keys}))')
simulator='{"venue":"simulator"}'
MERIDIAN_CHAOS_ACCOUNTS=
for new_account in "$simulator" "$simulator" "$fake_testnet"; do
  account_id=$(request --data "$new_account" "$url/v1/accounts" | field id)
  api_key=$(request --request POST "$url/v1/accounts/$account_id/api-keys" | field secret)
  MERIDIAN_CHAOS_ACCOUNTS+=" $account_id:$api_key"
done
export MERIDIAN_CHAOS_ACCOUNTS

[ $# -gt 0 ] || set -- all
uv run --locked python -m meridian.chaos \
  --project "$COMPOSE_PROJECT_NAME" --target "fake market and fake testnet" "$@"
