# Meridian on AWS

Two instances in Singapore, each in a CloudFormation stack of its own: the recorder, which is always on, and [the stack instance](#the-stack-instance), which runs the Docker Compose stack and is stopped when idle.

# The recorder

One always-on `t4g.micro` (Amazon Linux 2023, arm64) in Singapore records the Tape. Every 5 minutes it copies the closed segments to an S3 bucket, and a Mac pulls the last 7 days from there every hour. Everything but the reader's key is in one CloudFormation stack, `meridian-recorder`.

## Cost

Prices for ap-southeast-1, checked on 29 December 2026, without tax:

| Item | Price | A month |
| --- | --- | --- |
| t4g.micro | $0.0106 an hour | $7.74 |
| Public IPv4 address | $0.005 an hour | $3.65 |
| gp3 disks, 8 GB and 30 GB for the Tape | $0.096 per GB and month | $3.65 |
| S3 | $0.025 per GB and month | $0.03 for each day of Tape kept, at about 1 GB a day |

That is about $15 a month, plus S3, which adds about $0.75 to the monthly bill for every month of Tape kept. Nothing deletes from the bucket.

The CPU credits are in the default mode, `unlimited`: use above 10% of both CPUs, averaged over a day, costs extra. The recorder used about 2% in its first hour.

The account has a budget of $40 a month with e-mail alerts, created by hand under Billing, Budgets.

## Deploy

Needs Docker, the AWS CLI with its Session Manager plugin, and `aws login --profile meridian`.

```sh
deploy/aws/deploy-recorder.sh   # builds the image, creates or updates the stack, sets up the instance
deploy/aws/schedule-pull.sh     # creates the reader's key and loads the hourly pull on this Mac
```

Both can be run again. A deploy restarts the recorder, which leaves a Gap of a few seconds, only if its image or its systemd unit changed. The base images move, so a rebuild without a code change can also change the image.

The stack keeps the AMI it was created with, because another one replaces the instance. The instance does not update itself either.

## Look at it

```sh
export AWS_PROFILE=meridian
output() { aws cloudformation describe-stacks --stack-name meridian-recorder --output text \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue"; }
aws ssm start-session --target "$(output InstanceId)"
```

There is no SSH and no inbound rule. In the session:

```sh
sudo journalctl -u meridian-recorder -f       # the recorder
sudo journalctl -u meridian-tape-upload       # the uploads; a failed one is tried again after 5 minutes
systemctl list-timers meridian-tape-upload.timer
chronyc tracking                              # the clock, set by Amazon Time Sync
df -h /var/lib/meridian                       # the Tape's disk
```

Coverage, on the Mac: `uv run python -m meridian.coverage data/tapes/ec2/`

`data/tapes/ec2` links to `~/.local/share/meridian/tape`, because macOS keeps launchd jobs out of `~/Documents`. The pull's log is `~/.local/share/meridian/pull-tape.log`. A segment closes at 64 MiB, which took about 20 minutes in the first hour and takes longer in a quiet market, so the Mac is up to two hours behind.

## The Tape's disk

30 GB hold about 27 days at the rate of the first hour, 45 MB an hour compressed. Nothing on the instance deletes segments, and the recorder stops when the disk is full. Make room before that, in a session, after checking that the last upload succeeded:

```sh
sudo find /var/lib/meridian/data/tape -name '*.tape.gz' -mtime +14 -delete
```

The Tape has a disk of its own, so it can outlive the instance. To replace the instance (not tried yet), stop it, detach that disk, run `aws cloudformation deploy` with a new `ImageId`, and then `deploy-recorder.sh`. If the disk is lost, the bucket has every closed segment. A new Tape starts at Tape offset 0 again, so first move the old one out of the bucket's `tape/` and out of `data/tapes/ec2/`.

## Metrics

Off for now. To let the stack instance's Prometheus scrape the recorder (ADR 0014), allow port 9464 in the security group from the stack instance's security group only, write this to `/etc/meridian-recorder.env` with the instance's private address, and restart `meridian-recorder`:

```sh
RECORDER_OPTIONS=-e MERIDIAN_METRICS_PORT=9464 -p <private address>:9464:9464
```

## Stop the pull

```sh
launchctl bootout "gui/$(id -u)/meridian.pull-tape"
rm ~/Library/LaunchAgents/meridian.pull-tape.plist
```

## Remove everything

First [remove the stack instance](#remove-the-stack-instance). Then, with `output` from above. The last step but one deletes the whole recording.

1. Stop the pull, as above.
2. Delete the reader's key, without which the stack cannot delete its user, and remove the `[meridian-tape]` section from `~/.aws/credentials`:

   ```sh
   aws iam delete-access-key --user-name "$(output TapeReaderName)" \
     --access-key-id "$(aws configure get aws_access_key_id --profile meridian-tape)"
   ```

3. Stop the instance, so that the Tape's disk can be detached, and delete the stack. The bucket stays.

   ```sh
   bucket=$(output BucketName) instance=$(output InstanceId)
   aws ec2 stop-instances --instance-ids "$instance"
   aws ec2 wait instance-stopped --instance-ids "$instance"
   aws cloudformation delete-stack --stack-name meridian-recorder
   aws cloudformation wait stack-delete-complete --stack-name meridian-recorder
   ```

4. Delete the bucket with all segments: `aws s3 rb "s3://$bucket" --force`
5. Check that nothing is left: `aws resourcegroupstaggingapi get-resources --tag-filters Key=Project,Values=meridian` lists nothing, though a deleted resource can stay in the list for a while. The budget can be deleted by hand.

# The stack instance

One `m7g.xlarge` (Amazon Linux 2023, arm64, 4 vCPUs, 16 GB, not burstable) runs the full Compose stack, observability included. Everything is in the CloudFormation stack `meridian-stack`. Its one disk holds the images, the Compose volumes and `.env`, and outlives a stop, but not the instance.

## Cost of the stack instance

Prices for ap-southeast-1, checked on 30 December 2026, without tax:

| Item | Price | Running | Stopped |
| --- | --- | --- | --- |
| m7g.xlarge | $0.204 an hour | yes | no |
| Public IPv4 address | $0.005 an hour | yes | no, a stop gives it back |
| gp3 disk, 50 GB | $0.096 per GB and month | yes | yes |

So a running hour costs $0.21, and a month $4.80 even if the instance never runs. Beside the recorder, the budget of $40 leaves about 90 running hours a month. A month without a stop would cost $157. The daily stop below is free.

## Set it up

Needs the recorder's stack, `jq`, the AWS CLI with its Session Manager plugin, and `aws login --profile meridian`.

```sh
deploy/aws/stack.sh deploy   # creates or updates the instance and installs Docker and `meridian-stack` on it
deploy/aws/stack.sh shell    # a root shell on the instance
```

In that shell:

```sh
meridian-stack up            # builds and starts the full stack at main; `up <branch, tag or commit>` for another
cd /opt/meridian && docker compose run --rm gateway-cli create-user <username> --role user
```

The first `up` takes about 2.5 minutes. The images are built there, from the public repository, so push first. The first `up` also fills `/opt/meridian/.env` with random secrets. Later ones only add what is missing, because `GATEWAY_MASTER_KEY` unseals the stored Venue credentials.

`deploy` copies `meridian-stack.sh` from this checkout, so repeat it after changing that file. It leaves a running stack and lease alone.

## Use it, and stop it when idle

```sh
deploy/aws/stack.sh start     # the stack comes back by itself, in about a minute
deploy/aws/stack.sh connect   # until Ctrl-C: dashboard and gateway on localhost:18000, Grafana on localhost:13000
deploy/aws/stack.sh status    # the lease, the services, memory and disk
deploy/aws/stack.sh stop
```

- **Lease**: 3 hours after every start the instance shuts itself down. `stack.sh start 5h` gives another lease, and `stack.sh lease 5h` (or `90m`) sets it anew, from now.
- **Daily stop**: EventBridge Scheduler stops the instance at 09:00 Singapore time every day, whatever the lease says, in case the lease fails.

There is no idle detection, because the Binance feed always keeps the stack a little busy.

Bots on the laptop use `MERIDIAN_GATEWAY_URL=http://localhost:18000` while `connect` runs. Session Manager ends a forward after 20 minutes without traffic. Grafana's user is `admin`; its password is in `/opt/meridian/.env`.

An unchanged stack used 1.8 GB of memory, about 8% of the CPUs and 9.4 GB of the disk, images and build cache included.

## The recorder's Tape on it

In the root shell, with times in UTC:

```sh
meridian-stack pull-tape 2026-12-30T00:00Z 2026-12-30T06:00Z
cd /opt/meridian
uv run python -m meridian.backtest /srv/tapes/20261230T0000-20261230T0600 --symbol BTCUSDT \
  --from 2026-12-30T00:00:00Z --until 2026-12-30T06:00:00Z --out /srv/backtests/first
```

Each window gets a directory of its own. The pull goes back beyond the start of the window to the segments with the last book snapshots, which a Backtest needs, and which the recorder takes only when it connects, about once a day. It can therefore add up to about 1 GB. It stops before the disk has less than 15 GB free; delete directories in `/srv/tapes` to make room. Only closed segments are in the bucket, so the last hour or so is missing.

The Simulator writes a Tape of its own to its volume, about 1 GB a day while the instance runs, and nothing deletes it.

## Remove the stack instance

This deletes its databases, its `.env` and everything else on its disk:

```sh
export AWS_PROFILE=meridian AWS_REGION=ap-southeast-1
aws cloudformation delete-stack --stack-name meridian-stack
aws cloudformation wait stack-delete-complete --stack-name meridian-stack
```
