#!/usr/bin/env bash
# Start the stack in its own Compose project on a fake Binance, use it as an Operator, a User and a
# Bot, follow an Order's fill from the Simulator over the bus to the Ledger and back, watch the
# market, use the dashboard in a headless browser, and remove the stack again with its volumes.
# Needs `npm ci` and `npx playwright install chromium` in dashboard/ first.
set -euo pipefail

cd "$(dirname "$0")/.."
work=$(mktemp -d)
export COMPOSE_PROJECT_NAME="meridian-smoke-$$"
export COMPOSE_FILE=compose.yaml:deploy/smoke-test.compose.yaml
GATEWAY_OWNER_PASSWORD=$(openssl rand -hex 24)
GATEWAY_APP_PASSWORD=$(openssl rand -hex 24)
GATEWAY_OPERATOR_PASSWORD=$(openssl rand -hex 24)
GATEWAY_RELAY_PASSWORD=$(openssl rand -hex 24)
GATEWAY_MASTER_KEY=$(openssl rand -hex 32)
LEDGER_OWNER_PASSWORD=$(openssl rand -hex 24)
LEDGER_APP_PASSWORD=$(openssl rand -hex 24)
GRAFANA_ADMIN_PASSWORD=$(openssl rand -hex 24)
export LEDGER_OWNER_PASSWORD LEDGER_APP_PASSWORD GRAFANA_ADMIN_PASSWORD
export GATEWAY_OWNER_PASSWORD GATEWAY_APP_PASSWORD GATEWAY_OPERATOR_PASSWORD GATEWAY_RELAY_PASSWORD
export GATEWAY_MASTER_KEY
export GATEWAY_PORT=0 GRAFANA_PORT=0 GATEWAY_COOKIE_SECURE=false

clean_up() {
  local status=$?
  [ "$status" = 0 ] || docker compose logs --no-color || true
  docker compose --profile cli down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -r "$work"
}
trap clean_up EXIT

fail() { echo "smoke test: $1" >&2; exit 1; }
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

[ -x dashboard/node_modules/.bin/playwright ] || fail "run npm ci in dashboard/ first"
docker compose run --rm --no-deps -T --entrypoint promtool prometheus \
  test rules /etc/prometheus/rules.test.yml || fail "the Prometheus rules are wrong"
docker compose up --build --detach --wait \
  gateway gateway-relay simulator recorder ledger ledger-api tempo prometheus grafana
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

# The Simulator refuses Orders until it has a book, so submit new ones until one is taken.
submit_order() {
  request "${json[@]}" --header "Idempotency-Key: smoke-$1" "$account/orders" --data \
    '{"symbol":"BTCUSDT","side":"BUY","type":"LIMIT","price":"101","quantity":"0.1"}' | field id
}
order_status() {
  request "$account/orders" | python3 -c '
import json, sys
print(next(order["status"] for order in json.load(sys.stdin) if order["id"] == sys.argv[1]))' "$1"
}
fill_order() {
  local attempt order
  order_id=$(submit_order "$1-0")
  for attempt in $(seq 60); do
    order=$(order_status "$order_id")
    case $order in
      FILLED) return ;;
      REJECTED) order_id=$(submit_order "$1-$attempt") ;;
    esac
    sleep 1
  done
  fail "the Order did not fill: $(request "$account/orders")"
}
fill_order first

unpublished() {
  docker compose exec -T gateway-db psql -U gateway_owner -d gateway -qtA -v ON_ERROR_STOP=1 \
    -c 'SELECT count(*) FROM outbox WHERE published_at IS NULL'
}
for _ in $(seq 30); do
  [ "$(unpublished)" != 0 ] || break
  sleep 1
done
[ "$(unpublished)" = 0 ] || fail "the relay did not publish the events"
relayed=$(docker compose exec -T redpanda rpk topic consume fills --num 1 --offset start --format '%k %v')
[ "${relayed%% *}" = "$account_id" ] || fail "the bus delivered '$relayed'"
[ "$(field order_id <<<"${relayed#* }")" = "$order_id" ] || fail "the bus delivered '$relayed'"

holdings() {
  docker compose exec -T ledger-db psql -U ledger_owner -d ledger -qtA -v ON_ERROR_STOP=1 -c "
    SELECT string_agg(asset || '=' || total, ' ' ORDER BY asset) FROM (
      SELECT p.asset, trim_scale(sum(p.amount)) AS total
      FROM postings p JOIN ledger_accounts a ON a.id = p.ledger_account_id
      WHERE a.kind = 'holding' AND a.owner_account_id = '$account_id' GROUP BY p.asset) held"
}
for _ in $(seq 30); do
  [ -z "$(holdings)" ] || break
  sleep 1
done
[ "$(holdings)" = "BTC=0.1 USDT=-10.1" ] || fail "the Ledger booked '$(holdings)'"

docker compose exec -T redpanda rpk topic produce fills --key "$account_id" <<<'not an event'
dead_letter=$(docker compose exec -T redpanda \
  timeout 60 rpk topic consume dead-letters --num 1 --offset start --format '%k %v') || true
[ "$dead_letter" = "$account_id not an event" ] || fail "the dead-letter topic holds '$dead_letter'"

[ "$(as_bot "$account/balances")" = 200 ] || fail "the balances could not be read: $(cat "$work/body")"
held=$(python3 -c 'import json, sys; print(*(b["asset"] + "=" + b["holding"] for b in json.load(sys.stdin)))' <"$work/body")
[ "$held" = "BTC=0.1 USDT=-10.1" ] || fail "the gateway returned the balances '$held'"
[ "$(as_bot "$account/positions")" = 200 ] || fail "the positions could not be read: $(cat "$work/body")"
position=$(python3 -c 'import json, sys; print(*(p["symbol"] + "=" + p["quantity"] for p in json.load(sys.stdin)))' <"$work/body")
[ "$position" = "BTCUSDT=0.1" ] || fail "the gateway returned the positions '$position'"
[ "$(as_bot "$url/accounts/$account_id/balances")" = 404 ] || fail "the gateway forwarded a Ledger path"
# The gateway's image has a WebSocket client.
market=$(docker compose exec -T -e API_KEY="$api_key" gateway python - <<'PYTHON'
import json, os
from websockets.sync.client import connect

headers = {"Authorization": f"Bearer {os.environ['API_KEY']}"}
with connect("ws://127.0.0.1:8000/v1/market?symbol=BTCUSDT", additional_headers=headers) as market:
    while (tick := json.loads(market.recv(timeout=30)))["mid"] is None or not tick["trades"]:
        pass
print(tick["symbol"], tick["bid"]["price"], tick["ask"]["price"], tick["mid"])
PYTHON
)
[ "$market" = "BTCUSDT 100 101 100.5" ] || fail "the market stream sent '$market'"
published=$(docker compose --profile cli config --format json |
  python3 -c 'import json, sys; print(*(n for n, s in json.load(sys.stdin)["services"].items() if s.get("ports")))')
[ "$published" = "gateway grafana" ] || fail "published to the host: $published"

DASHBOARD_URL="$url" DASHBOARD_USERNAME=smoke DASHBOARD_PASSWORD="$password" \
  npm run --prefix dashboard smoke || fail "the dashboard does not work"

observability() {
  python3 deploy/check_observability.py "http://$(docker compose port grafana 3000)" "$@"
}
observability stack "$order_id"
observability no-secrets "$order_id" <<<"$password $api_key $(awk '/meridian_session/ {print $7}' "$work/c")"
[ "$(as_bot "$url/metrics")" = 404 ] || fail "the gateway publishes metrics to the host"
observability lag 0
docker compose stop ledger
fill_order second
observability lag 1
docker compose start ledger
observability lag 0
# An SLO has a budget once something it counts happened after Prometheus first looked.
[ "$(as_bot "$account/balances")" = 200 ] || fail "the balances could not be read: $(cat "$work/body")"
observability budgets 7
echo
echo "smoke test passed"
