#!/usr/bin/env bash
# The stack on Kubernetes, in a kind cluster of its own on this machine. README.md has the details.
#
#   stack.sh up                    create the cluster, or bring it up to date with this checkout
#            --fakes                 on a fake market and a fake testnet instead of the real ones
#            --observability         with Tempo, Prometheus and Grafana
#   stack.sh cli <arguments>       the Operator CLI, such as `create-user alice --role user`
#   stack.sh kubectl <arguments>   kubectl on this cluster
#   stack.sh down                  delete the cluster with all of its data and secrets
#
# MERIDIAN_KIND_CLUSTER names the cluster (meridian) and GATEWAY_PORT the port on 127.0.0.1 that a
# new cluster's gateway gets (8000). The passwords and the master key of .env.example are generated
# unless the environment has them. Those of a cluster that is there are kept.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
manifests=$root/deploy/kind
cluster=${MERIDIAN_KIND_CLUSTER:-meridian}
tools=$root/data/kind/bin
state=$root/data/kind/clusters/$cluster
node=$cluster-control-plane
images=(gateway ledger simulator)
wait_seconds=300

fail() { echo "stack.sh: $1" >&2; exit 1; }

# fetch <file> <sha256> <url>
fetch() {
  is_whole() { [ -e "$1" ] && [ "$(openssl dgst -sha256 -r "$1" | cut -d' ' -f1)" = "$2" ]; }
  ! is_whole "$1" "$2" || return 0
  mkdir -p "$(dirname "$1")"
  curl --silent --show-error --fail --location --output "$1.$$" "$3"
  is_whole "$1.$$" "$2" || { rm "$1.$$"; fail "$3 does not have the expected checksum"; }
  chmod 755 "$1.$$"
  mv "$1.$$" "$1"
}

get_tools() {
  local kind_version=v0.33.0 kubectl_version=v1.37.4 platform kind_sum kubectl_sum
  platform=$(uname -s | tr '[:upper:]' '[:lower:]')-$(uname -m | sed 's/x86_64/amd64/; s/aarch64/arm64/')
  case $platform in
    darwin-arm64)
      kind_sum=0c8c7dbe5e23594a198b786c4bc13dacc101fa6196b0cb0b23a1ca44e61f4b4f
      kubectl_sum=8d1fa50cc2f7d4bce004a0fd91c3e4d25cb4f8af4ba72c0ca2f6087c594b4e70 ;;
    darwin-amd64)
      kind_sum=5a99f26f57246dc9319dd294803313197a0f34d33c525b3ea8b655db5916ece0
      kubectl_sum=c05ca5243893c412800aae8f5fbec76408775bc4df5bff20c0d174cc8a51f410 ;;
    linux-arm64)
      kind_sum=20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2
      kubectl_sum=266da77a984d697e61062c7e37ddfee81b95804913ea7e564a9188a04784d871 ;;
    linux-amd64)
      kind_sum=aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
      kubectl_sum=dbb78632a3ce9f64c5dbe98bf4200d3063ef67f806745cdf95caf0e1497f4ca8 ;;
    *) fail "there is no kind for $platform" ;;
  esac
  kind=$tools/kind-$kind_version
  kubectl=$tools/kubectl-$kubectl_version
  fetch "$kind" "$kind_sum" \
    "https://github.com/kubernetes-sigs/kind/releases/download/$kind_version/kind-$platform"
  fetch "$kubectl" "$kubectl_sum" \
    "https://dl.k8s.io/release/$kubectl_version/bin/${platform/-//}/kubectl"
}

# With this cluster's kubeconfig only, never the user's own.
kubectl() { "$kubectl" --kubeconfig "$state/kubeconfig" --namespace meridian "$@"; }

is_there() {
  local clusters
  clusters=$("$kind" get clusters 2>/dev/null)
  grep --quiet --line-regexp --fixed-strings "$cluster" <<<"$clusters"
}

ensure_cluster() {
  (umask 077 && mkdir -p "$state")
  if is_there; then
    "$kind" export kubeconfig --name "$cluster" --kubeconfig "$state/kubeconfig" --quiet
    return
  fi
  # The port goes last, into the mapping that the file ends with.
  { cat "$manifests/cluster.yaml" && echo "        hostPort: ${GATEWAY_PORT:-8000}"; } |
    "$kind" create cluster --name "$cluster" --kubeconfig "$state/kubeconfig" --wait 180s --config -
}

# ensure_secret <name> <variable>...
ensure_secret() {
  local name=$1 manifest variable value saved
  shift
  if [ -n "$(kubectl get secret "$name" --ignore-not-found --output name)" ]; then
    for variable in "$@"; do
      saved=$(kubectl get secret "$name" --output "go-template={{index .data \"$variable\" | base64decode}}")
      [ "${!variable:-$saved}" = "$saved" ] ||
        fail "$variable in the environment is not the one this cluster's data was made with"
    done
    return
  fi
  manifest="{apiVersion: v1, kind: Secret, metadata: {name: $name}, stringData: {"
  for variable in "$@"; do
    value=${!variable:-}
    if [ -z "$value" ]; then
      # A new one would not open what the old one made.
      [ "$name" = grafana ] || [ -z "$(kubectl get pvc "data-gateway-db-0" --ignore-not-found --output name)" ] ||
        fail "the secret $name is gone, but not the data made with it; give $variable to restore it"
      value=$(openssl rand -hex 32)
    fi
    # They become part of URLs and of this manifest.
    [[ $value =~ ^[A-Za-z0-9_-]+$ ]] || fail "$variable may only have letters, digits, - and _"
    manifest+="$variable: \"$value\", "
  done
  kubectl create --filename - <<<"$manifest}}"
}

# config_map <name> <directory>
config_map() {
  kubectl create configmap "$1" --from-file "$root/deploy/$2" --dry-run=client --output yaml |
    kubectl apply --server-side --filename -
}

configure_observability() {
  ensure_secret grafana GRAFANA_ADMIN_PASSWORD
  config_map tempo tempo
  config_map prometheus prometheus
  config_map grafana-datasources grafana/provisioning/datasources
  config_map grafana-providers grafana/provisioning/dashboards
  config_map grafana-dashboards grafana/dashboards
}

# Builds each image and loads it under a tag of its content, so that only changed ones restart pods.
load_images() {
  local image id loaded=()
  for image in "${images[@]}"; do
    # One after another, because each compiles the engine and a small machine lacks memory for three.
    # Without provenance, which holds the time and would make every build another image.
    docker build --provenance=false --file "$root/deploy/$image.Dockerfile" --tag "meridian-$image:kind" "$root"
    id=$(docker image inspect --format '{{.Id}}' "meridian-$image:kind")
    id=${id#sha256:}
    docker tag "meridian-$image:kind" "meridian-$image:${id:0:12}"
    loaded+=("meridian-$image:${id:0:12}")
    printf '  - { name: meridian-%s, newTag: "%s" }\n' "$image" "${id:0:12}" >>"$state/kustomization.yaml"
  done
  "$kind" load docker-image --name "$cluster" "${loaded[@]}"
  docker image rm "${loaded[@]}" >/dev/null
}

# apply <selector>: apply that part of the stack and wait until it is ready.
apply() {
  local workload
  kubectl apply --selector "$1" --filename "$state/stack.yaml"
  for workload in $(kubectl get statefulsets,deployments --selector "$1" --output name); do
    kubectl rollout status "$workload" --timeout "${wait_seconds}s"
  done
}

up() {
  local market=real components=()
  while [ $# -gt 0 ]; do
    case $1 in
      --fakes) market=fake components+=(fakes) ;;
      --observability) components+=(observability) ;;
      *) fail "up does not know $1" ;;
    esac
    shift
  done
  ensure_cluster
  kubectl apply --filename "$manifests/base/namespace.yaml"
  # The Simulator's Tape and the Accounts' books belong to one market.
  kubectl label namespace meridian "market=$market" ||
    fail "this cluster has another market than the $market one; use another cluster, or delete it"
  ensure_secret gateway-db GATEWAY_OWNER_PASSWORD GATEWAY_APP_PASSWORD \
    GATEWAY_OPERATOR_PASSWORD GATEWAY_RELAY_PASSWORD
  ensure_secret gateway-master-key GATEWAY_MASTER_KEY
  ensure_secret ledger-db LEDGER_OWNER_PASSWORD LEDGER_APP_PASSWORD

  [[ " ${components[*]-} " != *" observability "* ]] || configure_observability

  {
    printf 'resources: [../../../../deploy/kind/base]\ncomponents:\n'
    [ -z "${components[*]-}" ] || printf '  - ../../../../deploy/kind/%s\n' "${components[@]}"
    echo 'images:'
  } >"$state/kustomization.yaml"
  load_images
  # Some files that it puts into ConfigMaps belong to other parts of the repository.
  kubectl kustomize --load-restrictor LoadRestrictionsNone "$state" >"$state/stack.yaml"

  apply '!stage'
  kubectl delete jobs --selector stage=setup --ignore-not-found
  apply stage=setup
  kubectl wait --for condition=complete jobs --selector stage=setup --timeout "${wait_seconds}s"
  # The Ledger first: an old one would move events it does not know to the dead-letter topic.
  apply stage=ledger
  apply stage=gateway
  echo "The stack is up at http://$(docker port "$node" 30080/tcp | head -1)"
}

# In a pod of its own, because the gateway's has no password of the Operator's role.
cli() {
  local image name=gateway-cli-$$ terminal=()
  image=$(kubectl get statefulset gateway --output 'jsonpath={.spec.template.spec.containers[0].image}')
  [ ! -t 0 ] || terminal=(--tty)
  kubectl run "$name" --rm --quiet --restart Never --stdin ${terminal[@]+"${terminal[@]}"} \
    --image "$image" --override-type strategic --overrides '{"spec": {
      "automountServiceAccountToken": false, "enableServiceLinks": false,
      "containers": [{"name": "'"$name"'", "env": [
        {"name": "PASSWORD", "valueFrom":
          {"secretKeyRef": {"name": "gateway-db", "key": "GATEWAY_OPERATOR_PASSWORD"}}},
        {"name": "MERIDIAN_GATEWAY_OPERATOR_DATABASE_URL",
         "value": "postgresql://gateway_operator:$(PASSWORD)@gateway-db/gateway"}]}]}}' \
    --command -- meridian-gateway "$@"
}

[[ $cluster =~ ^[a-z0-9][a-z0-9.-]*$ ]] || fail "$cluster is no name for a cluster"
command=${1:-}
[ $# = 0 ] || shift
case $command in
  up | cli | kubectl | down) get_tools ;;
  *) fail "$(sed -n '2,/^set/s/^# \{0,1\}//p' "$0")" ;;
esac
case $command in
  down)
    "$kind" delete cluster --name "$cluster" --kubeconfig "$state/kubeconfig"
    rm -rf "$state"
    ;;
  *) "$command" "$@" ;;
esac
