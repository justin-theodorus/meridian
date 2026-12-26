#!/usr/bin/env bash
# Run the outbox and tick tests against the stack's own Redpanda, in its own Compose project, instead of the
# mock broker that a plain pytest run uses.
set -euo pipefail

cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME="meridian-bus-test-$$"
export COMPOSE_FILE=compose.yaml:deploy/bus-test.compose.yaml
# Compose wants every variable set, even for services this never starts.
export GATEWAY_OWNER_PASSWORD=unused GATEWAY_APP_PASSWORD=unused
export GATEWAY_OPERATOR_PASSWORD=unused GATEWAY_RELAY_PASSWORD=unused
export GATEWAY_MASTER_KEY=unused
export LEDGER_OWNER_PASSWORD=unused LEDGER_APP_PASSWORD=unused GRAFANA_ADMIN_PASSWORD=unused

clean_up() {
  local status=$?
  [ "$status" = 0 ] || docker compose logs --no-color || true
  docker compose down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap clean_up EXIT

docker compose run --rm -T redpanda-topics
# Starting the stack again must not fail on topics that exist.
docker compose run --rm -T redpanda-topics
MERIDIAN_TEST_BUS=127.0.0.1:19092 uv run --locked pytest tests/gateway/test_outbox.py \
  tests/gateway/test_market.py::test_restarted_gateway_need_not_read_the_whole_day
