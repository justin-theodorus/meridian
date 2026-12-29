#!/bin/bash
# Pull the recorder's closed Tape segments of the last 7 days from S3: pull-tape.sh <bucket> <directory>
#
# Also removes older segments from the directory, but only those it pulled itself, which .pulled
# lists, and that are still in the bucket. Needs the AWS profile meridian-tape (schedule-pull.sh).
set -euo pipefail

bucket=$1
directory=$2
window_seconds=$((7 * 24 * 3600))
export AWS_PROFILE=meridian-tape AWS_REGION=ap-southeast-1 AWS_PAGER=""

mkdir -p "$directory"
cd "$directory"
touch .pulled
work=$(mktemp -d .partial.XXXXXX)
trap 'rm -r "$work"' EXIT

aws s3api list-objects-v2 --bucket "$bucket" --prefix tape/ --query 'Contents[].[Key]' --output text |
  sed -n 's|^tape/\([0-9]\{20\}_[+-][0-9]\{19\}\.tape\.gz\)$|\1|p' | sort >"$work/stored"

# The window begins inside the last segment that starts before it, so that one stays too.
start=$(($(date +%s) - window_seconds))
awk -v start="$start" '
  { names[NR] = $0; if (substr($0, 22, 11) + 0 <= start) first = NR }
  END { for (i = first ? first : 1; i <= NR; i++) print names[i] }' "$work/stored" >"$work/wanted"

while read -r name; do
  [ ! -e "$name" ] || continue
  aws s3 cp --only-show-errors "s3://$bucket/tape/$name" "$work/$name" </dev/null
  echo "$name" >>.pulled
  mv "$work/$name" "$name"
  echo "$(date '+%F %T') pulled $name"
done <"$work/wanted"

sort -u .pulled | comm -12 - "$work/stored" | comm -23 - "$work/wanted" >"$work/old"
while read -r name; do
  [ -e "$name" ] || continue
  rm "$name"
  echo "$(date '+%F %T') removed $name"
done <"$work/old"
sort -u .pulled | comm -23 - "$work/old" >"$work/pulled"
mv "$work/pulled" .pulled
