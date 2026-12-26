#!/usr/bin/env bash
# Start the stack in its own Compose project, use it as an Operator, a User and a Bot, relay an
# event to the bus, and remove it again with its volumes.
set -euo pipefail

cd "$(dirname "$0")/.."
work=$(mktemp -d)
export COMPOSE_PROJECT_NAME="meridian-smoke-$$"
GATEWAY_OWNER_PASSWORD=$(openssl rand -hex 24)
GATEWAY_APP_PASSWORD=$(openssl rand -hex 24)
GATEWAY_OPERATOR_PASSWORD=$(openssl rand -hex 24)
GATEWAY_RELAY_PASSWORD=$(openssl rand -hex 24)
GATEWAY_MASTER_KEY=$(openssl rand -hex 32)
export GATEWAY_OWNER_PASSWORD GATEWAY_APP_PASSWORD GATEWAY_OPERATOR_PASSWORD GATEWAY_RELAY_PASSWORD
export GATEWAY_MASTER_KEY
export GATEWAY_PORT=0 GATEWAY_COOKIE_SECURE=false

clean_up() {
  local status=$?
  [ "$status" = 0 ] || docker compose logs --no-color || true
  docker compose --profile cli down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -r "$work"
}
trap clean_up EXIT

fail() { echo "smoke test: $1" >&2; exit 1; }
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

docker compose up --build --detach --wait gateway gateway-relay
url="http://$(docker compose port gateway 8000)"
password=$(openssl rand -hex 16)
docker compose run --rm -T gateway-cli create-user smoke --role user <<<"$password"

request() { curl --silent --show-error --fail-with-body --cookie "$work/c" --cookie-jar "$work/c" "$@"; }
json=(--header 'Content-Type: application/json')

request "${json[@]}" --data "{\"username\":\"smoke\",\"password\":\"$password\"}" "$url/v1/sessions"
account_id=$(request "${json[@]}" --data '{"venue":"simulator"}' "$url/v1/accounts" | field id)
account="$url/v1/accounts/$account_id"
api_key=$(request --request POST "$account/api-keys" | field secret)

as_bot() { curl --silent --output "$work/body" --write-out '%{http_code}' --header "Authorization: Bearer $api_key" "$1"; }
[ "$(as_bot "$account")" = 200 ] || fail "the API key could not address its own Account"
[ "$(as_bot "$url/v1/accounts")" = 403 ] || fail "the API key could list Accounts"

# No Venue is connected yet, so no Order can be placed: save an event the way the gateway does.
docker compose exec -T gateway-db psql -U gateway_owner -d gateway -q -v ON_ERROR_STOP=1 -c "
  INSERT INTO outbox (event_id, account_id, topic, payload)
  VALUES (gen_random_uuid(), '$account_id', 'orders', 'smoke')"
unpublished() {
  docker compose exec -T gateway-db psql -U gateway_owner -d gateway -qtA -v ON_ERROR_STOP=1 \
    -c 'SELECT count(*) FROM outbox WHERE published_at IS NULL'
}
for _ in $(seq 30); do
  [ "$(unpublished)" != 0 ] || break
  sleep 1
done
[ "$(unpublished)" = 0 ] || fail "the relay did not publish the event"
relayed=$(docker compose exec -T redpanda \
  rpk topic consume orders --num 1 --offset start --format '%k %v')
[ "$relayed" = "$account_id smoke" ] || fail "the bus delivered '$relayed'"
echo
echo "smoke test passed"
