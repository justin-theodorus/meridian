#!/usr/bin/env bash
# The stack on its instance, as root. `stack.sh deploy` installs this as /usr/local/bin/meridian-stack.
#
#   meridian-stack up [ref]                 build and start the full stack at a branch, tag or commit
#                                           of the public repository (default main)
#   meridian-stack lease 5h                 stop the instance 5 hours from now (90m also works)
#   meridian-stack pull-tape <from> <until> copy the recorder's closed segments of that time from S3
#   meridian-stack status                   show the lease, the services and the resources in use
set -euo pipefail

export HOME=/root AWS_REGION=ap-southeast-1 AWS_PAGER=""
checkout=/opt/meridian
tapes=/srv/tapes
bucket_file=/etc/meridian-tape-bucket
default_lease=3h
# What a pull leaves free on the disk, for the stack's own volumes and the next image build.
reserved_bytes=$((15 * 1024 ** 3))

fail() { echo "$1" >&2; exit 1; }

# fetch <file> <sha256> <url>
fetch() {
  [ ! -e "$1" ] || ! sha256sum --check --status <<<"$2  $1" || return 0
  curl --silent --show-error --fail --location --output "$1.new" "$3"
  sha256sum --check --quiet <<<"$2  $1.new"
  chmod 755 "$1.new"
  mv "$1.new" "$1"
}

install_instance() {
  echo "$1" >"$bucket_file"

  # First, so that the instance also stops if the rest fails.
  cat >/etc/systemd/system/meridian-lease.service <<UNIT
[Unit]
Description=Stop the instance $default_lease after a start
After=systemd-logind.service
# So that a lease given through Systems Manager comes later and wins.
Before=amazon-ssm-agent.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/meridian-stack lease $default_lease

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --quiet --now meridian-lease

  # The compiler and zlib are for `uv run` on the instance, which builds the native module.
  dnf install --quiet --assumeyes docker gcc-c++ git jq zlib-devel

  local plugins=/usr/local/lib/docker/cli-plugins
  mkdir -p "$plugins" "$tapes"
  fetch "$plugins/docker-compose" e169103deb35aa6633a78eca0a2a0658275d573dd689a33c839c71badfa00cce \
    https://github.com/docker/compose/releases/download/v5.8.1/docker-compose-linux-aarch64
  fetch "$plugins/docker-buildx" 05c88e0f9152825e609a1cdb391faf14d5f94d23d071eaecb87bae69d98da8b8 \
    https://github.com/docker/buildx/releases/download/v0.39.1/buildx-v0.39.1.linux-arm64
  fetch /opt/uv.tar.gz 88e800834007cc5efd4675f166eb2a51e7e3ad19876d85fa8805a6fb5c922397 \
    https://github.com/astral-sh/uv/releases/download/0.11.21/uv-aarch64-unknown-linux-gnu.tar.gz
  tar --extract --gzip --file /opt/uv.tar.gz --directory /usr/local/bin --strip-components 1

  if [ ! -e /etc/docker/daemon.json ]; then
    mkdir -p /etc/docker
    cat >/etc/docker/daemon.json <<'JSON'
{
  "log-opts": {"max-size": "20m", "max-file": "3"},
  "builder": {"gc": {"enabled": true, "defaultKeepStorage": "8GB"}}
}
JSON
  fi
  systemctl enable --quiet --now docker
  [ -d "$checkout" ] || git clone --quiet https://github.com/justin-theodorus/meridian.git "$checkout"
}

lease() {
  [[ ${1:-} =~ ^([1-9][0-9]*)([hm])$ ]] || fail "a lease looks like 5h or 90m"
  local minutes=${BASH_REMATCH[1]}
  [ "${BASH_REMATCH[2]}" = m ] || minutes=$((minutes * 60))
  shutdown --poweroff "+$minutes"
}

# Fills in every secret that .env.example leaves empty and .env does not have yet. Never replaces
# one: the volumes were created with them, and the master key unseals the Venue credentials.
complete_env() (
  umask 077
  touch .env
  sed -n 's/^\([A-Z_]*\)=$/\1/p' .env.example | while read -r name; do
    ! grep --quiet "^$name=" .env || continue
    secret=$(openssl rand -hex 32)
    echo "$name=$secret" >>.env
  done
)

up() {
  local commit services
  cd "$checkout"
  git fetch --quiet --tags --force origin
  commit=$(git rev-parse --quiet --verify "origin/$1^{commit}" || git rev-parse --verify "$1^{commit}")
  git checkout --quiet --detach "$commit"
  complete_env
  docker compose build
  # The Ledger first: an old one would move events it does not know to the dead-letter topic.
  docker compose up --detach --wait ledger ledger-api
  # Without the one-shot services, whose exit --wait takes for a failure.
  mapfile -t services < <(docker compose config --format json |
    jq --raw-output '.services | to_entries[] | select(.value.restart) | .key')
  docker compose up --detach --wait --remove-orphans "${services[@]}"
  docker image prune --force >/dev/null
  echo "The stack runs at $(git log -1 --format='%h %s')"
}

# pull_segment <directory> <name> <bytes>
pull_segment() {
  local free
  [ ! -e "$1/$2" ] || return 0
  free=$(df --output=avail --block-size=1 "$1" | tail -1)
  [ $((free - $3)) -gt "$reserved_bytes" ] ||
    fail "less than $((reserved_bytes / 1024 ** 3)) GB would stay free; delete directories in $tapes"
  aws s3 cp --only-show-errors "s3://$(<"$bucket_file")/tape/$2" "$1/$2" </dev/null
}

pull_tape() {
  local from until directory segments first=0 last=-1 i name size start symbol missing
  from=$(date --date "$1" +%s)
  until=$(date --date "$2" +%s)
  [ "$from" -lt "$until" ] || fail "the time window is empty"
  mapfile -t segments < <(aws s3api list-objects-v2 --bucket "$(<"$bucket_file")" --prefix tape/ \
    --query 'Contents[].[Key, Size]' --output text |
    sed -n 's|^tape/\([0-9]\{20\}_[+-][0-9]\{19\}\.tape\.gz\)|\1|p' | sort)

  # A segment's name has the time of its first record, so the window begins inside the last segment
  # that starts before it.
  for i in "${!segments[@]}"; do
    start=$((10#${segments[i]:22:10}))
    [ "$start" -gt "$from" ] || first=$i
    [ "$start" -ge "$until" ] || last=$i
  done
  [ "$last" -ge 0 ] || fail "the bucket has no closed segment of that time"

  directory=$tapes/$(date --utc --date "@$from" +%Y%m%dT%H%M)-$(date --utc --date "@$until" +%Y%m%dT%H%M)
  mkdir -p "$directory"
  for ((i = first; i <= last; i++)); do
    read -r name size <<<"${segments[i]}"
    pull_segment "$directory" "$name" "$size"
  done

  # A Backtest needs a book snapshot of each symbol from before the window. The recorder takes them
  # only when it connects, about once a day, so go back until both are there.
  missing="BTCUSDT ETHUSDT"
  while [ -n "$missing" ] && [ "$first" -gt 0 ]; do
    first=$((first - 1))
    read -r name size <<<"${segments[first]}"
    pull_segment "$directory" "$name" "$size"
    for symbol in $missing; do
      # The raw snapshot follows its symbol in the record (marketdata/tape_codec.py).
      [ "$(zcat "$directory/$name" | grep --text --count "$symbol{\"lastUpdateId\"")" = 0 ] ||
        missing=$(xargs <<<"${missing/$symbol/}")
    done
  done
  echo "$((last - first + 1)) segments, $(du --summarize --human-readable "$directory" | cut -f1), in $directory"
  echo "Run a Backtest on them with --from $(date --utc --date "@$from" +%FT%TZ) --until $(date --utc --date "@$until" +%FT%TZ)"
}

status() {
  shutdown --show 2>&1 || true
  cd "$checkout"
  git log -1 --format='The checkout is at %h %s'
  [ ! -e .env ] || docker compose ps --all --format 'table {{.Service}}\t{{.Status}}'
  free --human
  df --human-readable /
}

case ${1:-} in
  install) install_instance "$2" ;;
  up) up "${2:-main}" ;;
  lease) lease "${2:-}" ;;
  pull-tape)
    [ $# = 3 ] || fail "usage: meridian-stack pull-tape 2026-12-30T00:00Z 2026-12-30T06:00Z"
    pull_tape "$2" "$3"
    ;;
  status) status ;;
  *) fail "$(sed -n '2,/^set/s/^# \{0,1\}//p' "$0")" ;;
esac
