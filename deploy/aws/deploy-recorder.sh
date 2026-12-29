#!/usr/bin/env bash
# Build the recorder's image and deploy it to its own instance in Singapore. Run it again to update
# the stack or the image; the recorder restarts only if its image or its unit changed.
# Needs Docker and a signed-in AWS profile named meridian.
set -euo pipefail

cd "$(dirname "$0")/../.."
export AWS_PROFILE=meridian AWS_REGION=ap-southeast-1 AWS_PAGER=""
stack=meridian-recorder

output() {
  aws cloudformation describe-stacks --stack-name "$stack" --output text \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue"
}

docker build --platform linux/arm64 --provenance=false \
  --file deploy/recorder.Dockerfile --tag meridian-recorder .

# A stack that exists keeps its AMI: another one would replace the instance.
parameters=()
if ! error=$(aws cloudformation describe-stacks --stack-name "$stack" 2>&1 >/dev/null); then
  [[ $error == *"does not exist"* ]] || { echo "$error" >&2; exit 1; }
  image_id=$(aws ssm get-parameter --query Parameter.Value --output text \
    --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64)
  parameters=(--parameter-overrides "ImageId=$image_id")
fi
aws cloudformation deploy --stack-name "$stack" --template-file deploy/aws/recorder.yaml \
  --capabilities CAPABILITY_IAM --tags Project=meridian ${parameters[@]+"${parameters[@]}"}

instance=$(output InstanceId)
bucket=$(output BucketName)
docker save meridian-recorder | gzip |
  aws s3 cp --only-show-errors - "s3://$bucket/deploy/recorder-image.tar.gz"
aws s3 cp --only-show-errors deploy/aws/install-recorder.sh "s3://$bucket/deploy/"

echo "Waiting for the instance to reach Systems Manager"
for attempt in {1..60}; do
  ping=$(aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$instance" \
    --query 'InstanceInformationList[0].PingStatus' --output text)
  [ "$ping" = Online ] && break
  [ "$attempt" -lt 60 ] || { echo "The instance did not reach Systems Manager" >&2; exit 1; }
  sleep 5
done

command=$(aws ssm send-command --instance-ids "$instance" --document-name AWS-RunShellScript \
  --query Command.CommandId --output text --parameters \
  "commands=['aws s3 cp --region $AWS_REGION --only-show-errors s3://$bucket/deploy/install-recorder.sh /root/ && bash /root/install-recorder.sh $bucket']")
status=Pending
while [ "$status" = Pending ] || [ "$status" = InProgress ]; do
  sleep 5
  status=$(aws ssm get-command-invocation --command-id "$command" --instance-id "$instance" \
    --query Status --output text)
done
aws ssm get-command-invocation --command-id "$command" --instance-id "$instance" \
  --query '[StandardOutputContent, StandardErrorContent]' --output text
[ "$status" = Success ] || { echo "Installing the recorder ended as $status" >&2; exit 1; }
