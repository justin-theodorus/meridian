# The recorder on AWS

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

With `output` from above. The last step but one deletes the whole recording.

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
