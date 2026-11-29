# Releasing the listener canary

## Before the first release: canary-iam.sh, never up.sh

`release.sh` refuses before any upload unless the listener role holds the commit's `Canary*` statements:

```
refusing: the listener role lacks or differs in CanaryAlarms, CanaryLogsInsights, CanaryReads, CanaryState (listener-policy.json); run pull/deploy/canary-iam.sh --dry-run, then canary-iam.sh
```

Do not run `up.sh` for this. It would also move the listener's launch template to the newest AMI, and run its security group, address,
bucket and parameter steps again. `canary-iam.sh` changes two things only.

1. **Dry run.** With the ci-runners credentials exported (`eval "$(aws configure export-credentials --profile ci-runners --format env)"`):

   ```bash
   pull/deploy/canary-iam.sh --also MetricsRead --dry-run
   ```

   `--also <Sid>` (repeatable) lets one statement besides `Canary*` differ. `MetricsRead` is `cloudwatch:GetMetricData` on `*`, read-only.
   `listener-policy.json` has it since #102, and `up.sh` was not rerun, so the live role lacks it. The diff prints it marked `[--also]`.
   A Sid named with `--also` that does not differ is reported and changes nothing. Any other differing statement, or the policy's
   `Version`, still refuses.

   It refuses any account but 243891825325. It prints:
   - the role policy's statement-level diff, live against `listener-policy.json`;
   - the launch template's decoded user-data diff, the live default version against `listener-boot.sh`, filled in with the live user data's
     own `@BUCKET@`, `@EIP_ALLOC@`, `@EIP@` and `@RUNNER_SGS@`.

   It writes nothing. Both diffs always print, even when one part refuses, so one dry run shows everything that is off. Expect four
   `+ Canary...` statements, `+ MetricsRead [--also]`, and three `+` lines that name the canary (two comments and the
   `canary-install.sh` line). It refuses (exit 1) if any statement outside `Canary*` and the `--also` ones differs, or any changed
   user-data line does not name the canary. That would mean the live role or template has drifted from main, which is `up.sh`'s change
   to make, and the operator's call.
2. **The operator's go**, on that output.
3. **The real run:** the same command without `--dry-run`:

   ```bash
   pull/deploy/canary-iam.sh --also MetricsRead
   ```

   If either part refuses, it prints both diffs and writes nothing.

   - It makes a template version from the live default (`--source-version`), with only `UserData` given, and reads it back. If anything
     but `UserData` differs from the default, it deletes the new version, keeps the default, and writes nothing else.
   - It runs `put-role-policy` with `listener-policy.json`.
   - It sets the new version as the template's default. The AMI and every other field stay as they were. The version reaches the
     listener the next time its instance is replaced.

   Run again, it prints `nothing to do`.
4. **Then the release** (`build.sh`, `release.sh`) as below.

The statements:

| Sid | Grants | Used by |
| --- | --- | --- |
| `CanaryLogsInsights` | `logs:StartQuery` on `/superci-pull/listener` and `/superci-pull/ec2-state`, any region | gate.py (timeline's Logs Insights reads) |
| `CanaryReads` | `logs:GetQueryResults`, `cloudwatch:GetMetricStatistics` on `*` | gate.py. Neither action takes a resource (inferred from the service authorization reference, from memory). |
| `CanaryAlarms` | `cloudwatch:DescribeAlarms` on `*` (read-only alarm state) | gate.py's `alarm_states` and the probe |
| `CanaryState` | `s3:PutObject` on `superci-pull-243891825325/canary-state/*` only | canaryd.py's copy of its state |

Changes from the first build:
- `cloudwatch:DescribeAlarmHistory` is gone. The canary calls `alarm_states(profile, now, now)`, which never reads the history.
- `DescribeAlarms` is on `*`, not scoped to the `superci-pull-` alarms (JSON has no comments, so the reason is here). An IAM simulation
  evaluates the alarm-level scope: `DescribeAlarms` on `alarm:superci-pull-listener-down` is allowed and on another alarm is denied, but
  a request evaluated against `*` is denied. The canary's call is `describe-alarms --alarm-name-prefix superci-pull-` (gate.py's
  `alarm_states`), a listing that names no alarm, and the simulator cannot show whether CloudWatch authorizes a prefix listing per alarm
  or against `*`. If it is against `*`, a scoped grant denies every canary check, which would make each one a no-check. The action is
  read-only alarm state.
- No CloudTrail grant. The canary's gate never calls `cloudtrail lookup-events` (see "What the canary reads").
- No new `PutMetricData`. The existing `Metrics` statement (`cloudwatch:namespace = superci-pull`) covers it.

The role already had `GetObject` and `ListBucket` on the release bucket (`Release`), so a missing state copy is a 404 and not a 403.

## What a release installs

`build.sh` adds these to the listener tree. `manifest.sh` hashes them, and `verify-release.sh` checks the `tools/` prefix along with
`bin/`, `deploy/` and `config/`.

- `tools/gate/{canary.sh,canaryd.py,gate.py}` and `tools/timeline/{timeline.py,apptoken.py}`
- `deploy/superci-canary.{service,timer}`, `deploy/superci-canary-observe.{service,timer}` and `deploy/superci-canary-probe.service`
- `deploy/canary-install.sh` and `deploy/canary-aws-config`

After the listener restarts, `release.sh` fetches `deploy/canary-install.sh` into a file it makes with `mktemp` as root (never a fixed
path in `/tmp`). It checks the file's sha256 against RELEASE.json, runs it as root and removes it. The script then:

1. Fetches each file above and refuses any whose sha256 is not RELEASE.json's.
2. Installs `jq`, `gh` (GitHub's rpm repo) and `python3.12` when rpm lacks them.
3. Puts the tools under `/opt/superci-canary/`, links `bin/python3` to `python3.12`, and puts the units in `/etc/systemd/system/`.
   Every file lands by rename, so a tick running at that moment finishes on its old files.
4. Runs `daemon-reload` and `enable --now` on both timers, then starts one observation. The probe unit has no timer and is not
   enabled: only `health` starts it.
5. Never touches `/var/lib/superci-canary`, the state.

`listener-boot.sh` runs the same script at boot. A failure there is logged and does not stop the listener.

## What verify-release.sh checks

On the listener it runs `canaryd.py health` (as root): up to 12 tries, 5 s apart (`CANARY_TRIES`). It passes only when all four hold:

- `superci-canary.timer` and `superci-canary-observe.timer` are `active`.
- `observe` read SUPERCI_JOBS within 180 s.
- A tick began within 180 s, or one is running now.
- The probe passed. Health starts `superci-canary-probe.service` and waits for it. That unit has the tick's user, `DynamicUser`,
  `StateDirectory` and environment, and a unit test holds them equal. It runs three things:
  - `aws --profile ci-runners sts get-caller-identity`, which must answer 243891825325;
  - `aws --profile ci-runners cloudwatch describe-alarms --alarm-name-prefix superci-pull- --max-items 1`;
  - `gh --version`.

  The probe keeps its result in the state as `probe`.

It prints one of:

```
ok    canary: timers active, SUPERCI_JOBS observed 12 s ago, last tick began 40 s ago, probe: account 243891825325, describe-alarms, gh version 2.62.0 (...)
FAIL  canary: the probe failed: cloudwatch describe-alarms: An error occurred (AccessDenied) ...
FAIL  canary: superci-canary.timer is inactive; observe last read SUPERCI_JOBS 900 s ago (...)
```

The probe is chosen over failing health on `nocheck >= 1` after a tick for three reasons:
- It answers within seconds. A full tick runs one gate per key, about 10 minutes each, far past verify's minute.
- It holds when no key is listed. A release made before anything is routed would pass a nocheck rule with nothing checked.
- A no-check is sometimes correct: under 1,500 GitHub reads, SUPERCI_JOBS unset, or the disk floor. A release must not fail on those.

## What the canary reads, and its disk

- **No CloudTrail.** gate.py's timeline rebuilds launches from CloudTrail only for a window with no `tl` line at all (one from before the
  listener wrote them), or under `--legacy`. A window with `tl` lines and no `machine.launched` is one whose machines were resumed or warm,
  and the listener's own lines are its record. The canary also runs the gate with `SUPERCI_TIMELINE_LEGACY=0`, which never rebuilds. The
  canary's verdict reads no timeline row: `unexplained p50` is report-only.
- **gate.py's cache** of GitHub answers is `/var/lib/superci-canary/gate-cache` (`--cache`). Each tick prunes it: anything over a day
  old (`CACHE_DAYS`), then the oldest entries until it is under 2 GB (`CANARY_CACHE_MB`). The cache 59015a8 wrote under
  `HOME/.cache/superci-timeline` is deleted.
- **A free-space floor.** A tick with under 3 GB free on the state's volume (`CANARY_MIN_FREE_MB`) runs no check. Each due key gets a
  tick with no check that says why, so `CanaryNoCheckTicks` shows it.

## After the first release: seed the SINCE of keys already routed

A key listed before the canary's first observation gets SINCE = SUPERCI_JOBS `updated_at`. That is later than the true routing whenever
the variable was written since then, and the key's `since_by` says so. Set the known T0s from today's stopgap by hand:

```bash
P='sudo env CANARY_STATE=/var/lib/superci-canary /opt/superci-canary/bin/python3 -B /opt/superci-canary/tools/gate/canaryd.py'
pull/deploy/ssh.sh "$P since test-go 2026-11-28T03:45:12Z"           # T0-tg.txt
pull/deploy/ssh.sh "$P since mind-snapshot 2026-11-28T17:51:33Z"     # T0-restore.txt
pull/deploy/ssh.sh "$P since verify-tools 2026-11-28T17:51:33Z"
```

Then stop the session watchers (watch9c.sh, watch14c.sh). Two canaries cannot roll a job back twice, because canary.sh's rollback reads
SUPERCI_JOBS again. They would still spend the read budget twice.

## Reading the state (read-only, for reporter sessions)

From the operator's host, with no SSH, using the S3 copy (at most one change old):

```bash
python3 pull/tools/gate/canaryd.py status --s3          # per key: SINCE, last outcome, last verdict, next check, ticks with no check, rollbacks; then the last 20 results
python3 pull/tools/gate/canaryd.py status --s3 --json   # the whole state
```

The live file on the listener:

```bash
pull/deploy/ssh.sh 'sudo env CANARY_STATE=/var/lib/superci-canary /opt/superci-canary/bin/python3 -B /opt/superci-canary/tools/gate/canaryd.py status'
pull/deploy/ssh.sh 'journalctl -u superci-canary -u superci-canary-observe -u superci-canary-probe --since -1h --no-pager'   # one JSON line per result
```

Metrics are in namespace `superci-pull`, us-east-1. No alarm reads them.

| Metric | Dimension | Meaning |
| --- | --- | --- |
| `CanaryRun` | none | 1 per tick. No data means the timer is not ticking. |
| `CanaryRollback` | `Job` = key | 1 per rollback. Sent at least once, from an outbox in the state. |
| `CanaryRollbackFailed` | `Job` | 1 per rollback GitHub refused. The job is still on superci. |
| `CanaryNoCheckTicks` | `Job` | Each tick, that key's ticks running with no check. 3 is canary.sh's old "no check for 3 ticks" notice. |

A batch CloudWatch refuses is sent again one datum at a time. A datum it calls invalid is dropped and recorded in `recent` as
`metric-dropped`. A throttle keeps the whole outbox for the next tick.

```bash
aws --profile ci-runners --region us-east-1 cloudwatch get-metric-statistics --namespace superci-pull --metric-name CanaryRollback \
  --dimensions Name=Job,Value=test-go --start-time "$(date -u -d '-24 hours' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" --period 3600 --statistics Sum
aws --profile ci-runners --region us-east-1 cloudwatch get-metric-statistics --namespace superci-pull --metric-name CanaryNoCheckTicks \
  --dimensions Name=Job,Value=test-go --start-time "$(date -u -d '-2 hours' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" --period 300 --statistics Maximum
```

A reporter session that polls `status --s3 --json` gets these from it:

- Rollbacks: `keys[*].rollbacks`.
- No-check runs: `keys[*].nocheck` at 3 or more.
- A stale canary: `jobs.at` or `ticked.at` older than a few minutes.
- A failing probe: `probe.ok` false.
