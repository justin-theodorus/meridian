#!/usr/bin/env bash
# Set up the recorder on its instance, or update it. deploy-recorder.sh runs this as root with the
# bucket's name. The recorder restarts only if its image or its unit changed.
set -euo pipefail

bucket=$1
export AWS_REGION=ap-southeast-1
home=/var/lib/meridian

rpm --quiet --query docker || dnf install --quiet --assumeyes docker

if ! grep --quiet LABEL=tape /etc/fstab; then
  [ "$(blkid --output value --match-tag LABEL /dev/sdf)" = tape ] || mkfs.xfs -L tape /dev/sdf
  echo "LABEL=tape $home xfs defaults,nofail 0 2" >>/etc/fstab
  systemctl daemon-reload
fi
mkdir -p "$home"
mountpoint --quiet "$home" || mount "$home"
install -d -o 10001 "$home/data"

# `docker run` in the foreground under systemd, because Docker's own restart policies leave a
# container alone after `docker kill`. --mount refuses to start without the Tape's disk.
unit=$(mktemp)
cat >"$unit" <<UNIT
[Unit]
Description=Meridian recorder
Wants=docker.service network-online.target
After=docker.service network-online.target
RequiresMountsFor=$home
StartLimitIntervalSec=0

[Service]
# RECORDER_OPTIONS holds more options for docker run.
Environment=RECORDER_OPTIONS=
EnvironmentFile=-/etc/meridian-recorder.env
ExecStartPre=-/usr/bin/docker rm --force recorder
ExecStart=/usr/bin/docker run --rm --name recorder --log-driver none \\
  --cap-drop ALL --security-opt no-new-privileges \\
  --mount type=bind,source=$home/data,target=/data \$RECORDER_OPTIONS meridian-recorder
ExecStop=/usr/bin/docker stop recorder
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
UNIT

cat >/etc/systemd/system/meridian-tape-upload.service <<UNIT
[Unit]
Description=Upload the Tape's closed segments to S3
RequiresMountsFor=$home

[Service]
Type=oneshot
DynamicUser=yes
TimeoutStartSec=15min
# The AWS CLI needs a home, and a dynamic user has none.
Environment=AWS_REGION=$AWS_REGION HOME=/tmp
# A closed segment never changes. The filters leave out .tape, .gz.partial and .torn-* files.
ExecStart=/usr/bin/aws s3 sync $home/data/tape s3://$bucket/tape \\
  --exclude * --include *.tape.gz --size-only --no-progress
UNIT

cat >/etc/systemd/system/meridian-tape-upload.timer <<UNIT
[Unit]
Description=Upload the Tape's closed segments every 5 minutes

[Timer]
OnCalendar=*:0/5

[Install]
WantedBy=timers.target
UNIT

systemctl enable --quiet --now docker
aws s3 cp --only-show-errors "s3://$bucket/deploy/recorder-image.tar.gz" - | docker load

running=$(docker container inspect --format '{{.Image}}' recorder 2>/dev/null || true)
wanted=$(docker image inspect --format '{{.Id}}' meridian-recorder)
installed=/etc/systemd/system/meridian-recorder.service
if [ "$running" = "$wanted" ] && cmp --silent "$unit" "$installed"; then
  echo "The recorder is up to date and was not restarted"
else
  install -m 644 "$unit" "$installed"
  systemctl daemon-reload
  systemctl enable --quiet meridian-recorder
  systemctl restart meridian-recorder
  echo "The recorder was started"
fi
rm "$unit"
systemctl daemon-reload
systemctl enable --quiet --now meridian-tape-upload.timer
docker image prune --force >/dev/null
