#!/bin/bash
# Run pull-tape.sh every hour on this Mac through launchd. Run it again after changing pull-tape.sh.
# The first run creates the reader's access key and appends it to ~/.aws/credentials.
#
# macOS keeps launchd jobs out of ~/Documents, so the job runs a copy of the script and keeps the
# Tape in ~/.local/share/meridian. data/tapes/ec2 links there.
set -euo pipefail

cd "$(dirname "$0")/../.."
export AWS_PROFILE=meridian AWS_REGION=ap-southeast-1 AWS_PAGER=""
label=meridian.pull-tape
home=$HOME/.local/share/meridian
plist=$HOME/Library/LaunchAgents/$label.plist
credentials=$HOME/.aws/credentials

output() {
  aws cloudformation describe-stacks --stack-name meridian-recorder --output text \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue"
}

bucket=$(output BucketName)
if ! grep -qsF '[meridian-tape]' "$credentials"; then
  key=$(aws iam create-access-key --user-name "$(output TapeReaderName)" --output text \
    --query 'AccessKey.[AccessKeyId, SecretAccessKey]')
  (
    umask 077
    printf '\n[meridian-tape]\naws_access_key_id = %s\naws_secret_access_key = %s\n' \
      "${key%%$'\t'*}" "${key##*$'\t'}" >>"$credentials"
  )
  # IAM takes a few seconds to accept a new key.
  sleep 15
fi

mkdir -p "$home/tape" data/tapes
install -m 755 deploy/aws/pull-tape.sh "$home/pull-tape.sh"
[ -L data/tapes/ec2 ] || ln -s "$home/tape" data/tapes/ec2

cat >"$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
    <string>$home/pull-tape.sh</string>
    <string>$bucket</string>
    <string>$home/tape</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$(dirname "$(command -v aws)"):/usr/bin:/bin</string></dict>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$home/pull-tape.log</string>
  <key>StandardErrorPath</key><string>$home/pull-tape.log</string>
</dict>
</plist>
PLIST
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "Pulling to $home/tape every hour; the log is $home/pull-tape.log"
