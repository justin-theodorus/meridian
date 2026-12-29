# Sourced by the chaos tests: creates a User and the Accounts of the Bots on a stack with fakes.

# create_chaos_accounts <gateway URL> <command that runs the Operator CLI>...
#
# Two Accounts on the Simulator and one on the fake testnet, exported as MERIDIAN_CHAOS_ACCOUNTS.
# The caller removes the file $cookies when it exits.
create_chaos_accounts() {
  local url=$1 password new_account account_id api_key fake_testnet
  local simulator='{"venue":"simulator"}'
  shift
  field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
  request() {
    curl --silent --show-error --fail-with-body --cookie "$cookies" --cookie-jar "$cookies" \
      --header 'Content-Type: application/json' "$@"
  }
  cookies=$(mktemp)
  password=$(openssl rand -hex 16)
  "$@" create-user chaos --role user <<<"$password"
  # On stdin, because arguments show in the list of processes.
  request --data @- "$url/v1/sessions" <<<"{\"username\":\"chaos\",\"password\":\"$password\"}"
  echo

  # The keys that tests/gateway/fake_binance.py knows.
  fake_testnet=$(python3 -c '
import json
keys = {"api_key": "FakeApiKey" * 6, "api_secret": "FakeApiSecret" * 5}
print(json.dumps({"venue": "binance_testnet", "venue_credentials": keys}))')
  MERIDIAN_CHAOS_ACCOUNTS=
  for new_account in "$simulator" "$simulator" "$fake_testnet"; do
    account_id=$(request --data "$new_account" "$url/v1/accounts" | field id)
    api_key=$(request --request POST "$url/v1/accounts/$account_id/api-keys" | field secret)
    MERIDIAN_CHAOS_ACCOUNTS+=" $account_id:$api_key"
  done
  export MERIDIAN_CHAOS_ACCOUNTS
}
