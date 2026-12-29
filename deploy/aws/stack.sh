#!/usr/bin/env bash
# The stack instance, from the laptop. Needs jq and a signed-in AWS profile named meridian.
#
#   stack.sh deploy        create or update the instance and what is installed on it, and leave it on
#   stack.sh start [5h]    start it with the default lease of 3 hours, or another one
#   stack.sh lease 5h      stop it 5 hours from now instead (90m also works)
#   stack.sh connect       forward the dashboard and Grafana to this machine until Ctrl-C
#   stack.sh shell         open a root shell, for `meridian-stack up` and the other commands there
#   stack.sh status        show the lease, the services and the memory and disk in use
#   stack.sh stop          stop it now
set -euo pipefail

cd "$(dirname "$0")/../.."
export AWS_PROFILE=meridian AWS_REGION=ap-southeast-1 AWS_PAGER=""
stack=meridian-stack
# Not the ports of a stack on this machine.
gateway_port=18000 grafana_port=13000

fail() { echo "$1" >&2; exit 1; }

output() {
  aws cloudformation describe-stacks --stack-name "$1" --output text \
    --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue"
}

check_lease() { [[ $1 =~ ^[1-9][0-9]*[hm]$ ]] || fail "a lease looks like 5h or 90m, not '$1'"; }

start_instance() {
  aws ec2 start-instances --instance-ids "$instance" >/dev/null
  aws ec2 wait instance-running --instance-ids "$instance"
  echo "Waiting for the instance to reach Systems Manager"
  for _ in {1..60}; do
    [ "$(aws ssm get-connection-status --target "$instance" --query Status --output text)" != connected ] || return 0
    sleep 5
  done
  fail "The instance did not reach Systems Manager"
}

on_instance() {
  local command status=Pending
  command=$(aws ssm send-command --instance-ids "$instance" --document-name AWS-RunShellScript \
    --parameters "$(jq --null-input --arg line "$1" '{commands: [$line]}')" \
    --query Command.CommandId --output text)
  while [ "$status" = Pending ] || [ "$status" = InProgress ]; do
    sleep 3
    status=$(aws ssm get-command-invocation --command-id "$command" --instance-id "$instance" \
      --query Status --output text)
  done
  aws ssm get-command-invocation --command-id "$command" --instance-id "$instance" \
    --query '[StandardOutputContent, StandardErrorContent]' --output text
  [ "$status" = Success ] || fail "The command on the instance ended as $status"
}

deploy() {
  local bucket error image_id script
  bucket=$(output meridian-recorder BucketName)
  local parameters=("TapeBucket=$bucket")
  # A stack that exists keeps its AMI: another one would replace the instance and its disk.
  if ! error=$(aws cloudformation describe-stacks --stack-name "$stack" 2>&1 >/dev/null); then
    [[ $error == *"does not exist"* ]] || fail "$error"
    image_id=$(aws ssm get-parameter --query Parameter.Value --output text \
      --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64)
    parameters+=("ImageId=$image_id")
  fi
  aws cloudformation deploy --stack-name "$stack" --template-file deploy/aws/stack.yaml \
    --capabilities CAPABILITY_IAM --tags Project=meridian --parameter-overrides "${parameters[@]}"
  instance=$(output "$stack" InstanceId)
  start_instance
  script=$(base64 <deploy/aws/meridian-stack.sh | tr -d '\n')
  on_instance "set -e
echo $script | base64 --decode >/usr/local/bin/meridian-stack.new
chmod 755 /usr/local/bin/meridian-stack.new
mv /usr/local/bin/meridian-stack.new /usr/local/bin/meridian-stack
meridian-stack install $bucket"
}

forward() {
  aws ssm start-session --target "$instance" --document-name AWS-StartPortForwardingSession \
    --parameters "portNumber=$1,localPortNumber=$2"
}

command=${1:-}
case $command in
  deploy) ;;
  start | lease | connect | shell | status | stop) instance=$(output "$stack" InstanceId) ;;
  *) fail "$(sed -n '2,/^set/s/^# \{0,1\}//p' deploy/aws/stack.sh)" ;;
esac
case $command in
  deploy) deploy ;;
  start)
    [ -z "${2:-}" ] || check_lease "$2"
    start_instance
    [ -z "${2:-}" ] || on_instance "meridian-stack lease $2"
    ;;
  lease)
    check_lease "${2:-}"
    on_instance "meridian-stack lease $2"
    ;;
  connect)
    echo "Dashboard and gateway: http://localhost:$gateway_port"
    echo "Grafana:               http://localhost:$grafana_port"
    forward 8000 "$gateway_port" &
    forward 3000 "$grafana_port" &
    wait
    ;;
  shell)
    aws ssm start-session --target "$instance" --document-name AWS-StartInteractiveCommand \
      --parameters 'command=["sudo -i"]'
    ;;
  status)
    state=$(aws ec2 describe-instances --instance-ids "$instance" --output text \
      --query 'Reservations[0].Instances[0].State.Name')
    echo "The instance is $state"
    [ "$state" != running ] || on_instance "meridian-stack status"
    ;;
  stop)
    aws ec2 stop-instances --instance-ids "$instance" >/dev/null
    aws ec2 wait instance-stopped --instance-ids "$instance"
    echo "The instance is stopped"
    ;;
esac
