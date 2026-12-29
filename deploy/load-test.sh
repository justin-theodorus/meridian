#!/usr/bin/env bash
# Start the stack in its own Compose project on a fake market, provision Bots on it, put load on it
# and remove it again with its volumes:
#
#   deploy/load-test.sh                               a short run at a low rate
#   deploy/load-test.sh run --rate 50 --seconds 60    the arguments go to `python -m meridian.loadtest`
#   LOAD_TEST_BOTS=200 deploy/load-test.sh knee       with more Bots than 50
#
# It proves that the load generator works. src/meridian/loadtest/README.md says how to measure a
# stack that is already up.
set -euo pipefail

cd "$(dirname "$0")/.."
work=$(mktemp -d)
export COMPOSE_PROJECT_NAME="meridian-load-$$"
export COMPOSE_FILE=compose.yaml:deploy/smoke-test.compose.yaml:deploy/load-test.compose.yaml
for name in GATEWAY_OWNER_PASSWORD GATEWAY_APP_PASSWORD GATEWAY_OPERATOR_PASSWORD \
  GATEWAY_RELAY_PASSWORD LEDGER_OWNER_PASSWORD LEDGER_APP_PASSWORD GRAFANA_ADMIN_PASSWORD; do
  export "$name=$(openssl rand -hex 24)"
done
GATEWAY_MASTER_KEY=$(openssl rand -hex 32)
MERIDIAN_LOADTEST_PASSWORD=$(openssl rand -hex 16)
export GATEWAY_MASTER_KEY MERIDIAN_LOADTEST_PASSWORD GATEWAY_PORT=0

clean_up() {
  local status=$?
  [ "$status" = 0 ] || docker compose logs --no-color --tail 200 || true
  docker compose --profile cli down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -r "$work"
}
trap clean_up EXIT

# One after another, because each compiles the engine and a small machine lacks memory for three.
for service in gateway ledger simulator; do docker compose build "$service"; done
docker compose up --detach --wait gateway gateway-relay simulator ledger ledger-api tempo
docker compose run --rm -T gateway-cli create-user loadtest --role user \
  <<<"$MERIDIAN_LOADTEST_PASSWORD"

[ $# -gt 0 ] || set -- run --rate 10 --seconds 20
command=$1
shift
load_test() {
  uv run --locked python -m meridian.loadtest "$@" --project "$COMPOSE_PROJECT_NAME" \
    --accounts "$work/accounts.json"
}
load_test provision --bots "${LOAD_TEST_BOTS:-50}"
load_test "$command" --target "fake market" "$@"
