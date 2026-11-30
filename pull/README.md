# superci-pull

GitHub runner scale sets served by EC2 spot in the `ci-runners` account (243891825325), one per runner size of
megpt-mono: `superci-2cpu`, `superci-4cpu`, `superci-8cpu`, `superci-16cpu` and `superci-32cpu`. GitHub holds every
job until a runner takes it; one listener reads each set's queue, keeps machines for it, and registers a machine's one
runner when the machine proves who it is. Its state is EC2's tags and GitHub's queues; a restart rebuilds the rest.
The sets are in the runner group `superci-pull`, which only megpt-mono may use.

A workflow asks for a size by its label:

```yaml
runs-on: superci-4cpu
```

## Tests

Every PR that touches `pull/` runs `pull/test-all.sh` and pastes its summary (the suite lines, the commit and the last line, `test-all: PASS`) into
the PR body. It runs every suite under `pull/` one at a time: each `*_test.sh`, each `test_*.py` and `*_test.py`, `go test` and `go vet` in each Go
module, found in the tree, so a new suite needs no edit. Its aws and gh are refusing fakes (`testdata/no-real-cli`) unless a suite brings its own,
and no credential reaches a suite: a test that reaches the real thing fails. Run only the deploy bash suites and you miss the Go suite, which
execs the same scripts (#128 changed `alarms.sh`, went green on the bash suites and red on `go test`). `pull/test_all_test.sh` tests the script.

## How it works

```
GitHub Actions service: each set's queue, statistics, JIT registration
     ^ long poll per set (GetMessage), AcquireJobs, DeleteMessage, GenerateJitRunnerConfig, RemoveRunner
     |
superci-pull: one process on one c7g.large, an Auto Scaling group of one in us-east-1, Elastic IP 32.202.70.249
  sessions  : one message session per set; a message is acknowledged only after it is handled
  budget    : one registration budget for every set, inside what GitHub leaves the organization (below)
  launcher  : per set, desired = min(max, assigned + waiting + pool); launches desired - live as instant EC2 Fleets
              of at most 250, capacity-optimized-prioritized over the size's types, listed fastest first (4 and 8 vCPU: m8azn,
              then m8a and r8a; the others: c8a and m8a, then c8i, m8i, c7a and m7a, then older families) x every zone of us-east-1 that
              offers them (5 of 6: use1-az3 offers none) at weight 2 and of us-east-2 (3 of 3) at weight 1; a
              region's spot shortfall goes to the other, then on-demand, at most 10% of the last half hour's
              launches. A size with `spot` (superci-4cpu and superci-8cpu since Nov 29) asks one spot fleet over its whole list
              (4 vCPU: m8azn, m8a, r8a, m7a and r7a .xlarge; 8 vCPU: m8a, r8a, m7a, r7a, m8i and r8i .2xlarge; spot placement
              scores 8 to 9 of 10 in both regions, where one type alone scored 1 to 3, Nov 29), then each type on demand in its
              order, whatever that share, for what spot could not start; its hibernated reserve stays on demand. `spot` false puts
              the size back on `on_demand`, which it keeps beside it. A size with `on_demand` (superci-4cpu and superci-8cpu from Nov 28) asks each of its types on demand in
              its order, us-east-1 before us-east-2 (or, with `on_demand_weights`, split by the region weights), whatever that share, and spot only for what on demand could not start:
              in F2 (Nov 27, unit-tests' volume) AWS took back 27 of 28 us-east-1 m8azn.xlarge spot machines in 18 minutes
              and 31 jobs with them, and the 146 on demand lost none. A size's `on_demand_first` leading types go first, spot then
              on demand outside that 10%, before any slower type: m8azn spot is thin (10 of 11 m8azn-only asks
              failed, Nov 26), on-demand m8azn.xlarge is $0.41/h against Blacksmith's $0.48/h for 4 vCPUs, and
              unit legs ran 12% slower on m8a and r8a (93 s against 83 s). A size's `spot_first` leading types
              (superci-8cpu's mix until Nov 28: m8azn.3xlarge) go first as spot alone and never on demand, then the others' spot: one
              spot ask over all of them is capacity-optimized, and superci-8cpu's jobs ran on r8a.2xlarge 33 times
              and m8a.2xlarge 4 times from one (Nov 26-27). m8azn.3xlarge on demand ($1.2388/h) would cost 2.40x
              Blacksmith per unit-tests leg; a ClientToken on every call
  /jit      : POST with the machine's signed identity document; a runner only for a machine never issued one, only
              once its grant has made the machine's claim (s3://superci-pull-claims-<account>/issued/<instance>),
              and its config leaves only after EC2 has the machine's superci-pull-issued tag
  /work /shim: the identity plane's dispatcher (Identity plane): a machine of a dispatch set takes the one job an
              identity's shim brings, with no registration
  lister    : lists the group's runners every 30 s (3 s a page), on its own: a slow GitHub slows only it
  reconciler: every 10 s lists EC2; adopts, ends machines whose job completed, stuck, overdue or shed ones, retires
              surplus idle runners (RemoveRunner first), accrues spend, applies the caps; its GitHub calls run apart
  metrics   : CloudWatch namespace superci-pull, every minute; alarms and a dashboard on them (deploy/alarms.sh)
     |
EC2 machines tagged purpose=superci-pull, superci-pull-deployment=superci-pull, superci-pull-set=<set>, and once
issued its runner superci-pull-issued=<when>
  our copy of the RunsOn ubuntu24 x64 image, the AMI id `config.json` pins for the region (`findImage`); boot.sh asks /jit, runs the runner for its one job and
  powers off (or powers off when told it gets none); the listener ends it when its job completes, whatever runs on
  it; metadata hop limit 1, so a job's containers cannot reach it
```

### What decides each fact

| Fact | Source | After a restart |
| --- | --- | --- |
| Jobs waiting, assigned, running | GitHub's statistics on each message | the session's first statistics; until then, and until every region is listed, nothing launches or ends and no machine is granted a runner |
| Machines | EC2 instances with the deployment's tag and a set's tag | the first listing of every region (machines are adopted) |
| Whether a machine was ever issued a runner | its claim `issued/<instance id>` in `superci-pull-claims-<account>`, made once (S3 create-if-absent) before its runner is registered; the tag `superci-pull-issued`, written before the config leaves, and any runner GitHub lists or a job message names after it are hints | the claim, which a grant must make (S3 is strongly consistent, EC2's tag reads are not); the listing's tags |
| A machine's runner, busy or not | JobStarted and JobCompleted, GitHub's runner listing, and GitHub's answer for the runner's name | the messages GitHub redelivers, the listing, and a check by name |
| A job a spot notice found running | the tag `superci-pull-noticed=<owner>/<repo>/<run>` | the tags of machines EC2 still lists (about an hour after a reclaim) |
| Who a machine is | the instance identity document EC2 signed (PKCS7, RSA-2048), checked against AWS's certificate | the same |
| The organization's registration rate (a gauge) | the advance of runner ids (one sequence for the organization), less ours | unknown for about 90 s after a start; admission does not read it |
| Spend today and this month | accrued from running machines at their pool's spot price | the SSM parameter `/superci-pull/spend` |
| Each set's burst and launch times | the SSM parameter `/superci-pull/pool/<deployment>`, one per deployment so no listener overwrites another's (`-pool-param` is the prefix); saved every minute, the carried burst held for the first window | the same parameter, if saved within the window |
| The listener's TLS key, which machines pin | the SSM SecureString `/superci-pull/tls` | the same key |

### Invariants

- **No job is lost inside our account.** GitHub redelivers a message until the listener acknowledges it, and the
  listener acknowledges only after it has acquired the message's jobs and taken in its statistics.
- **A machine ends only on proof that its runner can take no job.** The proof is one of:
  - GitHub's JobCompleted for its runner: the listener ends the machine, whatever runs on it;
  - GitHub's removal of its idle runner (GitHub refuses to remove a runner that holds a job);
  - GitHub's answer that it has no runner of the machine's id or name;
  - for a machine never issued one, three complete listings in a row with none of it;
  - its age past a bound (below).

  An ask is no proof of anything: anything on a machine can ask.
- **GitHub decides when the organization is full.** Registrations go on until GitHub refuses one; a refusal halves
  our rate and holds every ask, and a ceiling of our own keeps us alone inside GitHub's documented cap.
- **A machine gets one runner, ever.** The runner is named `<set>-<instance id>`. A grant first creates the
  machine's claim, the S3 object `issued/<instance id>`, with `If-None-Match: *`: of every grant, across restarts,
  forgotten listings and overlapping listeners, exactly one creates it (DDIA ch. 9, compare-and-set; ch. 8, a fencing
  token). The object holds that grant's token, so only that grant goes on after a lost answer or a refused
  registration. Then the listener registers the runner, writes the instance's `superci-pull-issued` tag, and only
  then lets the config leave; a claim another grant holds answers 410, a claim not known to be ours answers 429, and
  a tag it cannot write withholds the config, and the machine ends. Every later ask, from the boot script that lost its answer or from a job that kept
  the machine alive, is answered 410 with nothing, before and after any restart. A runner is never replaced: a
  machine that asks again holding an idle runner ends once GitHub removes the runner. No job inherits what another
  left on a machine, and no job can take a second runner from it.
- **Nothing is decided before every region is listed and the queue is known.** A region not yet listed would read
  as no machines: everything launched again, every runner of it an orphan.
- **The supply converges.** Every decision is level-triggered from the listings, so a lost answer, a crash or a dead
  machine is repaired by the next reconcile.

### Registration budget

GitHub documents a cap of 1,500 runner registrations in 5 minutes per repository, organization or enterprise, not
raisable (https://docs.github.com/en/actions/reference/limits). The page does not say what a refusal looks like; the
listener reads every error of a registration as one (a 429, a 403 with or without a rate-limit header, a 400, 409 or
422, a 5xx under load), except the answers that say something else: the runner exists, our credential is bad, the scale
set is gone, or we cancelled the ask. The budget admits on that answer, not on a guess:

- **GitHub's refusal is the one hard signal.** It halves the admitted rate (down to 0.1/s at the least), drops the
  saved tokens, and holds every ask for 5 s, doubling to a minute while GitHub keeps refusing. Nothing saves up and
  the rate does not climb during a hold; the rate climbs back to the ceiling in `recover_s` (120 s) from the end of
  the hold while GitHub refuses nothing. Every refusal is counted
  (`RegistrationRefusals`, its alarm), logged (`"msg":"registration refused by GitHub"`) and written to the timeline
  (`jit.refused`, `why` `refused`).
- **Below the admitted rate no machine waits.** The organization's estimated rate decides nothing.
- **A ceiling of our own** bounds our registrations whatever GitHub answers: `ceiling_rate` a second and
  `ceiling_burst` at once. It starts at 2 a second and 50 at once, 650 in 300 s, well inside GitHub's documented
  1,500; 50 covers most simultaneous bursts (the largest measured was 115 jobs within 3 s from four merge queue
  drafts, Nov 26 03:11Z, which then queue behind the tokens). `ceiling_rate` x `window_s` + `ceiling_burst` must not
  pass `cap` (1,500): config load and `-validate` refuse a ceiling that could, such as a `ceiling_rate` of 6.

  **Raising it.** Raise one step at a time, set in the override file named by `-config`, and only after 24 hours
  in which all three hold:

  1. `RegistrationRefusals` is 0 for the whole 24 hours.
  2. Blacksmith's Linux queue-wait p90 stays under 10 s (the baseline the share on superci must not worsen).
  3. `denied_tokens` (the listener's budget log line; `BudgetDenied` reason `tokens`) shows we actually
     hit the ceiling. A ceiling nobody reached is not what held a job back.

  | Step | `ceiling_rate` | `ceiling_burst` | Most in 300 s |
  | --- | --- | --- | --- |
  | 0 (default) | 2 | 50 | 650 |
  | 1 | 3 | 100 | 1,000 |
  | 2 | 4 | 150 | 1,350 |

  A step that brings a refusal goes back one step. The next step, 5 a second with 150 at once, is 1,650 in one window
  and is refused by the validation: past step 2 the rate and the burst trade off at `ceiling_rate` x 300 +
  `ceiling_burst` = 1,500 at most (4 a second with 300 at once, for one), and nothing there leaves room for anyone
  else's registrations in the organization.
- **When tokens are short, machines are served in order**: critical before batch before pool, and in each class the
  machine launched first. A machine turned away keeps its place while it keeps asking (6 s, two polls); the next
  tokens are owed to the machines ahead of it (`BudgetDenied` reason `queued`).
- The budget is one allocator with three classes. **Critical** is a registration for a job of the required check; it
  has a reserve (`critical_reserve`, 2 tokens, cut to the burst less one). **Batch** is a job the `batch` rule names
  (by default the events `schedule` and `workflow_dispatch`: cache-warm crons and load branches; `workflow_refs` and
  `jobs` add patterns): it borrows only tokens the reserve leaves. Every job no rule names is critical. A machine
  takes no job in particular, so the waiting jobs are shared out to the machines waiting for a runner in launch
  order, critical jobs first. **Pool** only fills the hot pool: it leaves half the saved-up burst to jobs and keeps
  to its own pace (`pool_rate` 5, and `pool_share` 0.9 of the admitted rate). A pool runner is a job's registration
  made ahead of it: every job takes one, so the pool's pace must keep up with the jobs (2 to 5 a second at full
  rollout); 0.5 a second left the pool empty after every burst.
- Across every set, machines waiting for a runner are bounded by what the budget admits in 90 s (a waiting machine
  is paid for). Past twice that, machines that have waited three minutes end.

The organization's rate is a gauge. Runner ids are one sequence for the organization, so the advance of the highest
id is everyone's rate. The listener learns the highest id from each of its own registrations (exact) and, when it
registers rarely, from a probe: a runner registered and removed at once, whose id is the head, exact (every 100 s at
most, inside the budget and counted as ours). A listing of every organization runner (44 pages at 4,300 runners,
about 1,600 of the App's shared 5,000 requests an hour at that pace) is only the fallback. Everyone else's rate is
the advance less ours. Against megpt-mono's jobs it reads within about 10%: 4.67 a second against 4.90 ± 0.50 job
starts on Nov 26 00:27-00:37Z, and 1.07 registrations per job at 08:30Z and 14:00Z on Nov 25.

Why not admit on the estimate: on Nov 26 it read 4.2 to 4.9 a second from 00:22Z for 21 minutes, the 20% margin it
kept admitted nothing, and ten test-go jobs waited 482 to 898 s. GitHub refused no one: Blacksmith's jobs in the
same minutes started in 6 s at the median and 19 s at most, the estimate passed 1,500 in 14 minutes of Nov 25-26,
and the listener logged no refusal in its 20 hours of logs.

The estimate is published as `OrgRegistrationRate`, `OthersRegistrationRate`, `OurRegistrationRate`,
`SpareRegistrationRate` and `RegistrationWindowUse`, and logged every 30 s (`"msg":"budget"`).

How the advance is measured, and how far off it can be:

- A head is the highest id GitHub has issued by a time. One from our own registration is exact. One from a listing
  of the organization's runners is a lower bound: an ephemeral runner is deleted after its job, so the newest ids
  can be gone already. It is short by at most what registered and finished within the listing.
- The rate is the advance between the head 300 s ago (interpolated) and the newest head, over at least 60 s.
  Others' rate is that advance less ours. A lower-bound head reads the rate low by at most (missed ids) / span:
  with jobs of 30 s or more and a 10-15 s listing, a few ids over 60-300 s, under 0.1/s.
- Ids are not dense if GitHub skips some. The advance then overstates the rate, which only makes us register less.
- The estimate admits and refuses nothing, so an error in it changes no decision; the ceiling and the backoff
  after a refusal bound our registrations.

Moving a job from Blacksmith to superci moves its registration rather than adding one, so a gradual ramp of the
fleet switch keeps the organization's total where it is. A test that adds jobs (a load test) adds registrations,
and at the organization's measured 3.5 to 4.5 a second it has almost nothing to add them into.

**Leases.** A lane that registers runners outside the listener (a test of another runner plane) takes from the same
cap, and a registration the budget did not know of brings GitHub's refusal nearer for the listener's own. Such a lane
asks first, on the admin endpoint (localhost; reach it from another host through `deploy/ssh.sh`):

```bash
curl -s -X POST 'localhost:8080/lease?n=40&ttl=120'            # {"id":"…","granted":7,"expires":"…"}
curl -s -X POST 'localhost:8080/lease/settle?id=<id>&made=7'   # how many it made; 204, or 410 if it expired
```

A lease is up to `n` registrations at batch priority (the identity plane's `/identities/token` takes one too, Identity hosts), prepaid out of the budget and held in flight (`pending`,
`leased` in `/state`) for `ttl` (at most 10 minutes). Settling turns the ones made into ours; one never settled is
released when it expires. A lane runs only the registrations it was granted.

### Machine identity

A machine POSTs `/latest/dynamic/instance-identity/rsa2048` from its metadata service. The listener verifies the PKCS7
signature with AWS's RSA-2048 certificate of the region the document names (`certs/`, from AWS's documentation),
requires account 243891825325, and serves the instance only if it is a machine of one of the sets. Its address plays
no part. The runner it registers is named `<set>-<instance id>`. A machine gets that one runner, ever (Invariants).
Anything else on the machine that reads the document (a job) gets 410 and nothing, while its runner holds the job
and after, across restarts of the listener.

### Pools

Each set keeps a hot pool of idle runners sized from the bursts its jobs come in. A job finds a ready runner when
fewer jobs than the pool arrived in the launch time up to it, since each job takes a runner and launches the next. So
the pool is, for each job the set saw in the last 30 minutes (`window_minutes`), how many jobs arrived within one
launch time up to and including it, taken at the 88th percentile (`quantile`), and never less than the largest such
burst of the last 5 minutes (`hold_minutes`: a pool runner retired is a registration and a boot spent for nothing).
The launch time is the set's own: the 90th percentile, over its last 64 launches, from the launch call to the
machine's first ask for its runner, so it follows the image and hydration. The wait for the registration budget is
left out: it is a rate no pool can buy ahead, and counting it fed back (a longer launch time sized a larger pool, whose
registrations lengthened the wait, to 244 s on a dev set). Until a set has eight launches it is
`ready_seconds` (22). A job arrives with its first JobAvailable or JobAssigned; GitHub assigns a set's jobs without
offering them first, and a job is known by its job id. Before Nov 25 19:00Z every arrival (and every `QueueWait`)
read as none and each pool stayed at its floor; the load tests above pinned their pools, which hid it.

The pool is the measured burst of the jobs routed to the set, bounded by a cap for the hour (UTC) and a floor that ships at 0 for every size and
hour: the caps are flat spend guards (120, 200, 250, 40 and 12) above the largest pool the weekday model below asks for, and a split size divides
its bounds among its sets. A burst of 0 (no job arrived in the last `window_minutes`, none is held or carried from before a restart) means nothing
is routed to the set, and its pool is 0 whatever a floor says. No idle runner is trimmed in the first window after a start, while the set has seen too
few jobs to size its pool.

Only routed jobs count as arrivals. superci's own maintenance runs are not routed demand: `no_demand` in the config names them by workflow ref
(`/ci-cache-warm\.yml@`: megpt-mono's cache-warm and hydration runs, which come by push to main, by schedule and by dispatch), and they take a machine like
any job and size no pool. It is narrower than `batch` on purpose. `batch` names the jobs that may wait for the registration budget (events `schedule` and
`workflow_dispatch`), and many of those are real work: a developer's dispatch of the selected backend tests, a load test started by dispatch, the scheduled
integration tests. Those are routed demand and size the pool they take their runners from.

No hand floor ships. The first design held 70 (4 vCPU) and 100 (8 vCPU) from 14:00 to 02:59Z and 1 otherwise. On Nov 26 at 23:57Z that held 70, 100 and 9
idle runners of 4, 8 and 2 vCPU (43.8 USD an hour with `SUPERCI_JOBS` unset), and after a restart at 02:48Z one cache-warm job per set raised the pool to
the hour's floor: about 171 registrations and 20 USD for no routed work. A floor is a pool no arrival asked for. A single job now warms what its own burst
needs (a burst of 1 is a pool of 1), 40 at once warm about 36, and the pool is 0 a window plus the hold (35 minutes) after the last routed job. Pins from
`/override` last only until the config changes or the listener restarts, and nothing needs one.

The cost is the hand floors' benefit, and it is not only the first wave of a surge after a quiet stretch. The replay below measured what they bought: at the
Nov 26 peak, p90 queue wait of 0 s on 4 vCPU and 5 s on 8 vCPU with floors of 70 and 100, against 17 s on 8 vCPU with the 30-minute quantile's pool alone,
because the registration ceiling (2 a second, 50 at once, not raised here) holds its refills, not the pool. So 8 vCPU is slower at a steady peak too, and the
first wave after a quiet stretch meets the pool of the jobs seen so far. 17 s is under the `queue-wait-p90` alarm (60 s) and above Blacksmith's 13 s. Batch and
other pool runners are taken by any job of their label, so a maintenance run takes a runner a routed job may have wanted; the launcher replaces it at once.
The dashboard's queue wait shows the cost. Lower the cost by raising the ceiling, or by a rule that warms a quiet set from the same hour's earlier days.

The measurement: in the Nov 26 16:02-16:22Z peak, 15 merge-queue runs brought 24 legs each on 4 vCPU and 2 on 8 vCPU, and 47 PR pushes brought 28
legs each on 8 vCPU. The jobs within 20 s up to each arrival were p50 33, p88 67 and p99 92 on 4 vCPU, and p50 34, p88 66 and
p99 98 on 8 vCPU. Up to 224 8 vCPU legs arrived in a minute and 548 in 5 minutes. Blacksmith's unit legs waited p50 8 s and p90
10 s on 4 vCPU, and p50 7 s and p90 13 s on 8 vCPU. A replay of those arrivals (each arrival takes an idle runner or the next one
registered; a launch asks for its token after a 25 s boot; tokens at the ceiling of 2 a second and 50 at once) waits p90 0 s on
4 vCPU and 5 s on 8 vCPU with floors of 70 and 100, and 17 s on 8 vCPU with the quantile pool alone (about 66), and 6 s there at a ceiling of 3/100.

Why this rule, measured on Nov 25 2026 (`tools/wait/`):

- The 4cpu canary (lint-test-backend's `verify-tools` and `test-go`, 17:03-17:25Z, 140 jobs) waited 22 s p50 and
  24 s p90. The pool read no arrivals and sat at its floor of 1: 17 jobs found a ready runner (2 s), 123 waited for a
  launch: Fleet 3.7 s, boot 16.7 s (EC2 to kernel 2.5-5 s, systemd and cloud-init 7 s, boot.sh 4 s), registration
  0.8 s, runner start 2 s.
- Demand at full rollout (Blacksmith's Linux jobs; a weekday is about 177,000): at the Nov 24 02:00Z peak, 4 vCPU
  takes 2.5 jobs a second, 39 in 20 s at the median and 105 at p90. One push brings up to 114 jobs of a size at once.
- A model of the listener over that weekday (pushes at each hour's rate, each with a real push's jobs; launch times
  from the canary; validated against the canary at 21.5 s p50 against 22 measured) meets a wait of p50 5 s and p90
  10 s at every size with this rule at $278 a day idle with plain machines (quantile 0.8) and $424 with hydrated
  ones (quantile 0.88, launch 38 s median). Launching for a run's later jobs ahead of them saves at most $3 a day: a
  push's jobs arrive together. A stopped or hibernated spot pool cannot be started reliably: a stopped spot machine
  is pinned to its type and zone, and 7 starts in 7 over 3 minutes were refused for capacity.

The quantile is the cost dial (`tools/wait/curve.py`, the weekday model, launch times as measured for plain machines).
A push's slowest job of a size is the most a required check of that push waits for a machine:

| quantile | idle $ a day | job wait p50 / p90 | push's slowest job p50 / p90 | pushes all warm |
| ---: | ---: | --- | --- | ---: |
| 0.80 | 278 | 2.0 / 8.9 | 2.0 / 13.3 | 68% |
| 0.85 | 319 | 2.0 / 5.9 | 2.0 / 11.0 | 75% |
| **0.88** | **350** | **2.0 / 3.5** | **2.0 / 9.5** | **79%** |
| 0.90 | 377 | 2.0 / 2.0 | 2.0 / 8.1 | 82% |
| 0.93 | 422 | 2.0 / 2.0 | 2.0 / 5.4 | 86% |
| 0.95 | 461 | 2.0 / 2.0 | 2.0 / 2.5 | 90% |

A push's jobs arrive together, so it is warm more often than independent jobs would be. With hydration before the ask
(launch 38 s median) the same push bar needs 0.93, at $510 a day.

### Sizes and split

| Label | Types | Max machines | Disk |
| --- | --- | --- | --- |
| superci-2cpu | m8a.large (2 vCPU, 8 GiB), then r8a.large, on demand | 600 | 40 GB |
| superci-4cpu | spot over m8azn.xlarge (5 GHz), m8a.xlarge, r8a.xlarge, m7a.xlarge, r7a.xlarge, then each on demand; the reserve m8azn.xlarge on demand | 1,200 | 60 GB |
| superci-8cpu | spot over m8a.2xlarge (8 vCPU, 32 GiB), r8a.2xlarge, m7a.2xlarge, r7a.2xlarge, m8i.2xlarge, r8i.2xlarge, then each on demand; the reserve m8a.2xlarge on demand (the 8 vCPU instance-type trial's type) | 600 | 80 GB |
| superci-16cpu | `.4xlarge` | 100 | 120 GB |
| superci-32cpu | 17 `.8xlarge` (no c5) | 50 | 150 GB |

Memory is 2 GiB per vCPU (c families), 4 (m) or 8 (r); the 2, 4 and 8 vCPU sizes have 4 or more, as Blacksmith's runners do, since a unit-test leg needs 11 GB on 4 vCPUs. On 2 vCPUs (Nov 29 lab, megpt-mono's 2 vCPU job commands run by hand on the pinned image, each in a cgroup of its own): the most a job held was lint-test-backend's unit plan, 1,775 MiB anonymous, which left a c8a.large (4 GiB) 1.4 GiB available with no runner on it; t3-environment-ci's pnpm install ran 42 s there against 22 s on an m8a.large, the same CPU, its writes held to the smaller page cache. The root grows to the disk at boot: the image's own cloud-init does not grow it. One set hands out about 15 jobs a second; `"split": K`
runs a size as K sets (`superci-4cpu`, `superci-4cpu-2`, …), each carrying the size's label, and GitHub spreads the
label's jobs across them (measured below). A split changes at the next start. A set the config no longer has is
drained first: its session asks for no job (max 0), its machines end as their jobs complete or as idle supply, and
once it holds no machine it is deleted at GitHub, so no job fails.

### Lifetimes, spend and lost jobs

- The listener bounds every machine, whatever runs on it:
  - a job may run `job_minutes` + `margin_minutes` (360 + 30) from when it started (JobStarted);
  - an idle runner retires (removed, then its machine ends) once the machine is `max_age_hours` (8) old, and a
    machine never issued one ends then;
  - any machine ends at 8 h plus a job's length.

  The machine also powers itself off at 8 h plus a job's length, and after 15 minutes without reaching the listener
  (it holds no runner then). A job can stop those timers; it cannot stop the listener's.
- Spend is accrued every 10 s from each running machine's price: its pool's spot price (refreshed every 30
  minutes; for on-demand, and a spot machine with no price yet, its type's on-demand list price from `prices.go`, or $0.155 per vCPU-hour for a type missing there), its gp3 volume and its public IPv4 address ($0.005/h). Data
  transfer out is not counted. At `daily_usd` (3,000) or `monthly_usd` (45,000) every set keeps no pool. A
  dispatch set still gives each job it holds a machine, and a canary rolls back to Blacksmith on
  `superci-pull-spend-capped`, so the jobs after it run there; a scale set launches nothing. At 110% of a cap a
  dispatch set launches nothing and fails at once each job still waiting for a machine (its shim exits 1), so none
  waits out its timeout; running jobs finish. `superci-pull-spend-daily` alarms at 80% of the cap the listener runs with. To keep CI going,
  raise the cap (override file) or send the jobs back to Blacksmith: unset megpt-mono's `SUPERCI_JOBS`. The estimate
  bounds the bill; it is not the bill.
- A job lost to a spot reclaim is re-run once with GitHub's re-run API, only on proof of the reclaim:
  - the job completed on a machine AWS gave notice it takes back (the notice is recorded on the machine as
    `superci-pull-noticed`), or
  - the job's machine left before the job completed, and EC2 says a spot interruption terminated it, or
  - a dispatched job the dispatcher lost to a reclaim it learnt of (Identity plane, Reclaim): that is its proof.

  It is re-run once its run has completed (GitHub re-runs a job only in a completed run), and only if GitHub
  concluded the job `failure`; a job that succeeded, or that a person cancelled, is left alone. A run's lost jobs go in
  one "re-run failed jobs" request when they are its only failures, else one at a time, each after the attempt the last
  one started has completed: GitHub takes no re-run while a run re-runs, and reads the run completed for a while after
  one (Nov 28 00:04Z: a sibling asked 3 s later was refused 403 and never re-run), so a run asked to re-run is held until
  GitHub shows it running, at most 10 minutes. A job is re-run once, ever: before the request the listener takes a
  create-only claim, `issued/rerun-<owner>.<repo>.<run>-<sha256 of the job's name>`, holding the GitHub job id, and a job
  whose claim holds another id (its re-run lost again) is left red. A start rebuilds the list from the notice tags of
  the machines EC2 still lists, about an hour after a reclaim: a scale set's machine's `superci-pull-noticed`, and a
  dispatch machine's `superci-pull-noticed` with `superci-pull-noticed-runner` (the identity) and
  `superci-pull-noticed-job` (the job's name), written when its job is lost. `LostJobs`, `LostJobsReRun`,
  `LostJobsReRunRefused` (re-run once already) and `LostJobsReRunErrors` count what it did each minute.

### Cache seam

The S3 actions cache plugs in at three places: one line of `boot.sh` after the metadata token (`T=`) is fetched, an
`IamInstanceProfile` (read-only) in `setRegion.ensureTemplate` (`fleet.go`), and an `iam:PassRole` statement for
that profile in `deploy/listener-policy.json`. Nothing else in the listener knows about the cache.

The cache is `cache/` (its own Go module; `cache/README.md` says what it is). Its write isolation depends on one job
per machine, which is the invariant above: a machine that ran a second job could take the first job's credentials from
the daemon (`cache/SEAM.md`, "One job per machine").

The same machine script starts the machines' Docker Hub mirror, `pullcache registry` on `127.0.0.1:8258`, which answers
Docker's pulls from our ECR and leaves Docker Hub as Docker's fallback; see `cache/README.md`, "Docker Hub mirror", for
how it works, `deploy/ecr-mirror.sh` and `deploy/ecr-sync.sh`, and its rollback.

Seen on the real image (Nov 25 2026): a c6i.xlarge of the fleet's image (`ami-0178d4ab7f659a2cc`), launched by hand with
the `superci-pull-cache-machine` profile and not tagged `superci-pull`, ran `boot.sh`'s two cache lines from user data.
The line exited 0, `pullcache.service` was serving from the region's bucket 3 s after boot, `externals/node24/bin/node`
was the 19 MB wrapper over the runner's `node.real`, and a token with an issuer and key id of its own was refused with
`refused: signed by a key GitHub does not list (iss "https://probe.example/issuer", kid "probe-kid")`. No job ran on it.

#### Deploy the cache seam

Deployed Nov 25 2026 12:09Z with round 2 (`pull-prod-r2`): every runner template's version 21 names the
`superci-pull-cache-machine` profile, and the machines launched since carry it. The steps below are how it was done,
and how to do it again on a fresh deployment. Every command uses `--profile ci-runners`. The order matters: the
policy before the listener, the listener last.

1. **Check the cache is there** (read-only).
   ```bash
   for r in us-east-1 us-east-2; do
     aws --profile ci-runners s3 ls s3://superci-pull-cache-243891825325-$r/bin/ --region $r        # pullcache-linux-amd64, -arm64, pullcache-lambda-arm64.zip, up.sh
     aws --profile ci-runners lambda get-function-configuration --region $r --function-name superci-pull-cache-broker --query '[State,LastUpdateStatus]' --output text   # Active Successful
   done
   aws --profile ci-runners iam get-instance-profile --instance-profile-name superci-pull-cache-machine --query 'InstanceProfile.Roles[].RoleName' --output text   # superci-pull-cache-machine
   ```
2. **Release the cache from main** (`bin/up.sh` is the commit's `machine-up.sh`; it reads the issuer from
   `bin/issuer` when one exists). A machine that boots after this starts the daemon, if it has the role. One without
   the role runs on GitHub's own cache.
   ```bash
   pull/deploy/build.sh /tmp/release
   pull/cache/deploy/release.sh /tmp/release
   ```
3. **Let the listener pass the role.** This only adds a statement; the running listener is unaffected.
   ```bash
   aws --profile ci-runners iam put-role-policy --role-name superci-pull --policy-name superci-pull --policy-document file://pull/deploy/listener-policy.json
   ```
4. **Build, test and release the listener** (the release restarts it; a graceful stop closes its sessions, the next
   opens at once). `deploy/test.sh` runs the tests of both modules on a tagged instance; `deploy/build.sh` builds
   the release, the listener and the cache's binaries (it tests `pull/` only).
   ```bash
   pull/deploy/test.sh
   pull/deploy/release.sh /tmp/release pull/deploy/ssh.sh
   ```
   The listener makes a new launch template version at start, because `sameData` finds the latest has no profile.
   Machines already running, and the idle pool from before the release, keep the old version: they run on GitHub's
   cache until they end, and a machine lives for one job.
5. **Attach the instance profile: check it took** (the template versions, then the first machines).
   ```bash
   for r in us-east-1 us-east-2; do for set in 2cpu 4cpu 8cpu 16cpu 32cpu; do
     aws --profile ci-runners ec2 describe-launch-template-versions --region $r --launch-template-name superci-pull-superci-$set --versions '$Latest' \
       --query 'LaunchTemplateVersions[0].[VersionNumber,LaunchTemplateData.IamInstanceProfile.Arn]' --output text; done; done   # .../instance-profile/superci-pull-cache-machine
   aws --profile ci-runners ec2 describe-instances --region us-east-1 --filters Name=tag:purpose,Values=superci-pull Name=instance-state-name,Values=pending,running \
     Name=iam-instance-profile.arn,Values='*superci-pull-cache-machine' --query 'length(Reservations[].Instances[])'     # grows as machines start
   pull/deploy/ssh.sh "grep -c 'iam:PassRole' /var/log/superci-pull/listener.jsonl"   # 0: no launch refused for the role
   ```
   Every launch refused with `iam:PassRole` (the listener's `fleet` events, the `LaunchShortfall` metric and its
   alarm) means step 3 did not apply: apply it again, or roll back (below).

#### Verify the first real job hits the cache

Any job of a superci set that uses `actions/cache` (or `setup-*` with a cache) on a machine launched after the release.
The runner machines take no inbound connection, so the daemon's journal is read through a temporary opening, or the
S3 and broker evidence below is read instead.

- **The entry reached S3** (definitive, needs no machine access). A save is `v1/<d|r>/<repository id>/<scope>/<version>/<key>`,
  `d` for the default branch's scope and `r` for any other:
  ```bash
  aws --profile ci-runners s3 ls s3://superci-pull-cache-243891825325-us-east-1/v1/ --recursive | sort | tail -5
  aws --profile ci-runners logs tail /aws/lambda/superci-pull-cache-broker --region us-east-1 --since 30m   # issued for <scope>, or refused with iss and kid
  ```
  The next job with the same key restores it: its restore step says "Cache restored from key" and the daemon logs
  `restore "<key>": found ...`.
- **The daemon's journal on the machine.** Find the machine (`aws ec2 describe-instances` as in step 5, by its
  `i-...` in the job's runner name), open port 22 on the runner group `superci-pull-runner` of its region for your
  address only, push a temporary key with EC2 Instance Connect, and close the port after:
  ```bash
  sudo journalctl -u pullcache -o cat     # serving GitHub's cache at http://<private ip>:8257 from superci-pull-cache-243891825325-<region> ...
                                          # restore "<key>": found ...   save "<key>": saved N MB   (a hit and a save)
  sudo journalctl -u pullcache -o cat | grep refused:     # <method> "<key>": refused: <why> (iss "<issuer>", kid "<key id>")
  ```
- **A `refused:` line names what the first job's token carries.** The daemon logs the token's `iss` and `kid`, never
  the token. Every refused job is a cache miss, never a failed job.
  - `iss` is not `https://token.actions.githubusercontent.com`: `ISSUER=<that iss> pull/cache/deploy/up.sh`. It sets
    the broker's issuer and writes `bin/issuer` in each bucket, which every machine that boots afterwards reads. Run
    `up.sh` without `ISSUER` later and the value stays; `ISSUER=default` clears it.
  - `kid` is not in GitHub's JWKS: the runtime token is signed by other keys. The broker takes
    `BROKER_JWKS_URL=<url> pull/cache/deploy/up.sh`. A machine's daemon has no knob for it yet: it needs
    `PULLCACHE_JWKS_URL` in `machine-up.sh`, and a new release of that script.

#### Roll back the cache seam

From fastest and smallest to full. None touches the listener's sessions, `SUPERCI_JOBS` or the push plane.

1. **Stop using the cache for new machines, at once, with no restart.** Remove the machine script. A machine that
   finds none starts no daemon and runs on GitHub's own cache; the profile stays attached and harmless.
   ```bash
   for r in us-east-1 us-east-2; do aws --profile ci-runners s3 rm s3://superci-pull-cache-243891825325-$r/bin/up.sh --region $r; done
   ```
   Put it back with step 2. Machines already running keep their daemon until they end.
2. **Take the profile off the templates.** Roll the listener back to the previous commit with the Roll back recipe
   below (a release of an older commit of main). The previous binary embeds
   the old `boot.sh`, so its user data differs from the latest template version and it makes a new version, without
   the profile and without the daemon line.
3. **Only then drop the `PassCacheRole` statement**, if wanted: `git show pull-prod:pull/deploy/listener-policy.json`
   to a file, then the `put-role-policy` of step 3 with it. Dropping it first makes every launch of a template that
   still names the profile fail.
4. **Remove the cache itself** (buckets stay): `pull/cache/deploy/down.sh`. Nothing in the listener needs it gone.

## Identity plane

GitHub caps runner registrations at 1,500 in 5 minutes for the organization, and the organization sat at that cap at
peak on Nov 26: superci jobs waited up to 300 s for a registration and the canaries were rolled back. A size whose
entry in `config.json` says `"dispatch": true` registers nothing per job. Persistent runner identities, registered
once on identity hosts, take its jobs, and each job still runs on a fresh single-use machine. A size moved to dispatch
has no scale set and no message session; its old scale set drains and is deleted, as a dropped set is. A dispatch
size is one set (`split` 1), since an identity names its size, not a set of it.

- **Identities.** An identity is a classic runner named `superci-id-<size>-<n>`, labelled with its size, on an
  identity host tagged `superci-pull-role=identity` and `superci-pull-deployment=<deployment>`. Its `bin/Runner.Worker`
  is the shim (`shim/`). The identity's `.credentials` and `.credentials_rsaparams` never leave its host; its
  `.runner` holds no secret and goes to the machine.
- **The dispatcher** is in the listener, on its TLS port (8443). A machine POSTs `/work` and a shim POSTs `/shim`,
  each with its EC2-signed identity document as the body (16 KiB at most), `Connection: Upgrade` and
  `Upgrade: superci-dispatch/1`, over HTTP/1.1. The answer is `101` and frames follow:
  `<u8 type><u32 little-endian length><payload>`.

  | Type | Name | From | Bound |
  | ---: | --- | --- | --- |
  | 1, 2 | STDOUT, STDERR | machine | 1 MiB a frame; 4 MiB a job together, past which frames are dropped and counted |
  | 3 | EXIT | machine | exactly 4 bytes (i32); ends the job; one a job, the rest dropped |
  | 4 | INFO | machine | 4 KiB a frame, 64 a job, a JSON object of `instance`, `boot`, `t_hdr`, `t_spawn`, `t_exit`, `rc` only |
  | 5 | PIPE | shim | 1 MiB a frame; 33 MiB held while the job has no machine |
  | 6 | JOB | dispatcher | 64 KiB: `{"runner", "token", "job": {run, job, name, repo}}` |
  | 7 | PING | both | empty, every 20 s; 60 s of silence ends the connection |
  | 8 | PAIRED | dispatcher | 1 KiB: `{"instance", "token"}` |

  Any other type, or a frame past its bound, ends the connection. What a machine sends while its shim is away is held
  for the shim up to 8 MiB, each frame counted at its payload and 64 bytes more, so a flood of empty frames is bounded
  too; past it frames are dropped and counted, and the one EXIT is always held. A `/shim` caller must be an identity
  host of this deployment and send its `.runner` in base64 as
  `X-Superci-Runner`; the agent name decides the set, and a `.runner` holding a field of the credential files is
  refused (403). Any instance of the account can call `/shim`, job code included, and each read of its tags spends
  the account's EC2 Describe budget: an identity host's tags are trusted for 5 minutes, an instance that is not one is
  refused for 1 minute without asking EC2 again, and at most 4 reads run at once, past which a caller gets 503. A
  `/work` caller must be a machine of a dispatch set that never held a claim (410 otherwise).
  `/agent` answers a dispatch machine with `agent.py`.
- **Pairing.** Each dispatch set keeps a queue of waiting machines, oldest first (the warmest), and a queue of jobs.
  The dispatcher reads the job's id and names from the listener's first message (`NewJobRequest`, at most 32 MiB) and
  keeps no secret field of it. A shim whose connection broke before PAIRED replays its job on a new connection: the
  replay takes the queued job's place, so a job is one job however often it arrives. To pair, the dispatcher takes the
  machine's claim (`issued/<instance>`, made once, holding the pair and the job's names) with a fresh token, sends JOB
  to the machine and PAIRED to the shim, takes the job's own claim (`issued/job-<job id>`, holding `<instance>.<token>` and, on a second line, the
  job's run, name, repository and identity, so a job lost after a restart can be re-run), and writes the first PIPE
  byte. A claim whose answer S3 lost is asked again with the same token, which finds it taken by that token if it
  landed: a machine's claim 3 times before the machine is spent, the job's claim for up to 3 minutes. Past those 3
  minutes the shim may have given up, so the job is stranded instead (Resume), once S3 answers: the first of the two
  claims to land decides whether the job was handed. A job that has
  spent 3 machines on claims S3 never answered waits 30 s before each next one, so a lasting S3 fault does not churn
  the set's machines. **The job's claim is the handed point.** Before it, any failure spends the machine (it is ended
  and never offered again) and puts the job back at the head of its queue. After it, the job goes to no other machine,
  across restarts and overlapping listeners: a replay of a handed job is sent the PAIRED of the pair that has it. A
  stop lets the hand-offs in flight finish for 5 s first.
- **Resume.** A side whose connection broke after the handed point reconnects with `X-Superci-Resume:
  <instance>.<token>` for up to 3 minutes. Each retry waits a random time up to a ceiling that doubles from 1 s to 15 s with
  each failure in a row (the shim and the agent both; the agent also waits at least a 503's `Retry-After`), so a
  restarted listener is not met by every side at once, and none starts a retry after the 3 minutes end. The token carries the job's id, so a new dispatcher reads the job's claim:
  it must name the pair (it was taken only once the machine's claim held that token), or the answer is 410. A pair
  never handed is also 410: the shim drops its job's bytes once PAIRED comes, so it cannot start the job again. A job
  with no claim at all is **stranded** on its first resume, by a side whose pair the machine's claim names: the job's
  claim is taken with no pair (naming the stranded pair on its second line), so no pair can be handed the job after,
  and the job is reported among the set's lost jobs, marked unrun. Every strand of one pair writes the same claim, so a
  lost answer or a strand from each side finds it its own. Bytes
  in flight at the break may be lost; the shim sends what it read while away, and the machine sends its EXIT again
  until a clean close follows it. A PIPE frame whose send failed is sent on the machine's next connection: a failed
  send puts no whole frame on the wire, and the agent acts only on whole frames, so no byte reaches the Worker twice.
- **Ending a connection.** Once the EXIT reaches the shim, both connections end with TLS close_notify and a FIN, and
  the dispatcher reads and drops what each peer still sends for up to 5 s before it closes the socket: a socket closed
  with bytes unread sends a reset, which discards the EXIT still on its way. A stop starts no hand-off, lets those in
  flight finish for 5 s, and ends every connection, which each side rejoins on the next dispatcher.
- **Loss.** A machine away for 3 minutes with no EXIT, a job past `job_minutes` + `margin_minutes`, or a machine
  past its life loses its job: the shim gets exit code 1, which is no TaskResult, and the identity's listener fails
  the job. A reclaim loses it sooner (below). A shim that is away loses nothing: the machine renews its job itself, so the job runs on to its EXIT
  however long the shim stays away. An EXIT that comes while the shim is away ends the machine and is held for the
  shim until 3 minutes after the shim left. A spot reclaim's lost job is re-run as a scale set's is, known by its
  machine and found in its run by its name (an identity takes many jobs). A stranded job is re-run the same way with no
  reclaim to prove: no machine ever got its bytes, so its failure is superci's own.
- **Reclaim.** AWS's notice that it takes a dispatch machine back reaches the dispatcher from the machine: boot.sh
  watches IMDS's `spot/instance-action` and posts `/notice` with its identity document and the instance-action
  (`X-Superci-Action`), again until the listener answers. The dispatcher acts on the document's instance only, and
  refuses (400) a notice from an on-demand machine, which AWS does not reclaim, or an instance-action whose time is more
  than a minute past or three minutes ahead, which no notice AWS gives now has: a stale one replayed. A notice that did
  not come is caught by the listing of EC2 the reconciler makes anyway (every 10 s, at most once a second a region): it
  also asks for `shutting-down` and `stopping`, a few more instances on the same pages, and a dispatch machine it shows
  leaving with a `Server.SpotInstance*` state reason is reclaimed; one leaving for another reason is left to the window.
  A reclaimed machine with no job ends at once; one being paired is spent and the job paired again, unless PAIRED had
  gone, when the job is lost at its handed point. A handed job is lost at once, waiting on no write to the machine: no
  frame starts on its connection after, its shim gets exit code 1, the machine ends (terminated by the next pass), and
  the job is reported with the reclaim as the proof its re-run needs, since it is failed before AWS takes the machine
  and its run may complete before EC2 could prove the reclaim. Its notice tag is not written, so a restart before the
  re-run forgets it, as it forgets a job lost at the window.
- **Machines.** A dispatch machine carries `superci-pull-mode=dispatch`, so a scale set and a dispatch set of one size
  never take each other's machines. Its demand is the jobs waiting plus the jobs running, and its pool follows the
  jobs that arrive at the dispatcher, by the same rule as a scale set's (Pools). It ends when its EXIT has been
  relayed or held for a shim that is away, when it has had no connection for 3 minutes (and is 8 minutes old: its warm takes up to 5), when it
  has waited past `max_age_hours`, past its life, or as surplus: the newest machines without a job first, after 20 s
  of surplus, never in the first window after a start. It holds no runner, so its end needs no GitHub fence. A
  dispatch machine left with no dispatch set, as when its size moved back to a scale set, may be running its job: it
  is ended only past a machine's life, not at 10 minutes as other machines of no set are, and it powers off by itself.
- **Names.** The lister takes a set's runners by `<set>-i-`, the form of a machine's runner. An identity is never a
  machine's runner or an orphan, and nothing removes one.
- **Metrics,** per dispatch set under the `Set` dimension: `JobsWaiting`, `Machines`, `Pool`,
  `OldestWaitingJobAgeS`, `DispatchIdleMachines`, `DispatchRunning`, and each minute's `DispatchHandoffs`,
  `DispatchRetries`, `DispatchResumes`, `DispatchLostJobs` and `DispatchDroppedFrames`. Their jobs' waits for a machine
  are in `QueueWait`, and their oldest wait in the alarms' `OldestWaitingJobAgeS`.
- **Limits.** A crash in a hand-off fails that job once (Known limits). A dispatch set's pool is carried across a
  restart as a scale set's is (`Carry`, `Resume`); it starts from the saved burst. Moving a size back to a scale set fails the jobs its machines run.

### Hibernated pool

A dispatch size may keep `hibernated` machines behind its running pool (`hib.go`; 0, the default, keeps none and the
set runs as it did). They are booted, hydrated and pinned like any machine, then hibernated, so a hand-off's replacement
is a resume, ready about 10 s later with its page cache and pin, instead of a cold launch's 47 s.

- **Launch.** On demand only (EC2 stops no one-time spot machine), one CreateFleet a type in the size's order over
  every zone, from a template of each type (`<deployment>-<set>-hib-<type>`): an encrypted gp3 root of the type's
  memory plus `disk_gb`, 4,000 IOPS and 1,000 MiB/s, and `HibernationOptions.Configured`. The set's own template is
  unchanged. A zone EC2 refuses for capacity is left out and its share asked of the others. Machines carry
  `superci-pull-hib=<root GiB>`. At the spend cap the pool launches nothing; past the hard stop its machines end.
- **Boot.** The pin must be the hibernation-capable image (`deploy/image.sh`, "The hibernation-capable image" below). A pool
  template's user data is the set's boot script with two changes (`hibUserData`); the set's own template is main's, unchanged.
  First, it runs `boot.sh` as its own unit, `superci-boot`, with the environment, mask, limits, `TasksMax` and `Delegate` it has under
  cloud-init, and only once (a lock in `/var/lib/superci-boot`; a failed `systemd-run` runs nothing). Under cloud-init's config
  stage, which `boot.sh` never ends, `hibinit-agent` (ordered after it) never starts and nothing hibernates. Second, its pre-read
  is sized by the image's root snapshot (read once from DescribeImages) less the root partition's start, and `disk()` leaves
  the root's grow to the image's hibinit step, which does it before or as `boot.sh` runs (two on-line resizes at once fail
  one, and a failed hibinit step makes no swap file).
- **RunsOn's `ro_syn` rule.** The image masquerades port-443 connections to GitHub and AWS for a machine's first two minutes
  (nft table `ip ro_syn`, chain `post`, flushed by `runs-on-syn-reroll-stop.timer` at 120 s of uptime) so a SYN lost early in
  boot is retried on a new source port. A sleeper that parks before 120 s resumes with the rule on, and each resume's address
  bounce (networkd deletes and re-adds the DHCP address, again 2 s later) makes the kernel destroy every masqueraded entry:
  the connections opened in the first 2 s hang for 45 s (Nov 29 conntrack lab: 28 of 38 and 22 of 35 resumed machines
  stalled). In dispatch mode `boot.sh`'s `rosyn` runs before the machine's first ask for work, only where the metadata
  service says hibernation is configured and the table exists: it stops the timer and, in one `nft -f` transaction, replaces
  the chain's rule with the same match and ct timeout and `snat to <the machine's address> fully-random`, which an address
  bounce leaves alone (0 of 22 and 1 of 34 stalled; the one was a SYN loss, the stall cold machines have). On any error it
  flushes the chain (RunsOn's own timer does that at 120 s) and logs why to the boot log; it never fails the boot. A machine
  that cannot hibernate keeps the image's rule and timer. It ships in `boot.sh`, so with a release, not an image build.
- **Sleep.** A pool machine that asks `/work` with no job waiting is never put in the idle queue: it is hibernated
  (StopInstances `Hibernate=true`), and a `/work` from it meanwhile is answered 503. With a job waiting it takes it. EC2
  refuses a machine's hibernation in its first-launch window (`not ready to hibernate yet`, fitted at 90 s for 4cpu and 98 s
  for 8cpu, Nov 28), and refuses a whole call while any one machine in it is in that window: on Nov 28 at 23:13Z us-east-1's
  calls of 17 to 67 refills were refused whole for 2 minutes, and none slept until the youngest was ready. So a machine is
  first asked 90 s after its launch (`hibSoon`), never with the ready ones before then. The ready ones go in calls of at
  most 50, oldest first. A call refused as not ready is split at once: the machine EC2 names, and every machine launched
  no earlier, wait, and the older ones are asked again in the same tick. A refusal that names no machine halves the call,
  older half first. Each call splits at most 12 times a tick. A machine still not ready is asked again after 15, 30 and
  then 60 s, until 6 minutes after its launch, and only then ended (only one EC2 named; a machine left out by its age, or
  by a refusal that names none, is never ended for it). Any other refusal ends it at once, and counts toward the
  breaker. A hibernation EC2 took but has not listed stopped within 3 minutes of the call ends the machine too.
- **Restart.** A new listener adopts the pool from its first listing: a machine EC2 lists stopped is asleep, one stopping is
  hibernating, and one running or pending is a refill still booting when it was never resumed (its LaunchTime within a minute
  of its root volume's attach time: a start moves LaunchTime and never the attach, and a resumed sleeper's start is at least
  its boot, EC2's not-ready window and its hibernation, about 1m48s, after it) and no job of the old process is reattached to
  it. A refill counts in the reserve (`back_booting`), so the refill launches none for it, and at `/work` it parks even with
  a job waiting, since the old process may already have asked its hibernation; a listing that shows it stopping or stopped
  makes it hibernating (timed by the 3 minutes from that listing) or asleep. A refill whose job reattaches leaves the reserve.
  The surplus trim skips a refill (it neither ends one nor counts it), so turning the pool off or lowering its reserve at
  a restart cannot end one whose job's agent has not reconnected: it is trimmed once it parks, and a refill that does neither
  ends as "no connection".
  A running pool machine resumed before, or whose listing shows no root attach time, is a running machine of the set, as
  any is: unknown is used. Before this, every in-flight refill came to `/work` as a running machine and the refill launched
  one more for each (Nov 29 02:26Z: 135 launched two seconds after the start, 145 idle against a pool of 25).
- **Resume.** Each launcher tick draws the oldest hibernated machines for the running pool's deficit before it launches
  cold (`Plan`): a resuming machine counts as supply. Starts are batched (50 a call) and a throttle is asked again with
  backoff, so none is dropped. The agent sees that it slept (`CLOCK_BOOTTIME` past `CLOCK_MONOTONIC`) and asks
  `/work` at once, which puts the machine in the idle queue. A resume EC2 refuses, or one that has not asked `/work`
  within 30 s, is ended and launched cold for. The pool's own deficit is refilled in the background.
- **No capacity** (`hibice.go`). A stopped machine starts only in its own zone and on its own type, so EC2's
  `InsufficientInstanceCapacity` (or `InsufficientCapacity`, `Unsupported`) for a resume keeps the sleeper asleep. Its pool
  (region, zone, type) cools for 10 minutes and `Draw` skips it, and the job is owed a cold launch. A start that succeeds in
  the pool, or a machine CreateFleet places there, ends the cooling at once. The sleeper's age still bounds it. Counted as
  `ResumeICE`, not as a fallback. `Draw` takes the size's first type's sleepers before its others. With autoscale, where a
  resume is drawn only for a waiting job, that job is still waiting after the ICE, so it stays owed and launches cold.
- **No quota** (`hibice.go`). The account's on-demand vCPU quota (`VcpuLimitExceeded`, `InstanceLimitExceeded`; `MaxSpotInstanceCountExceeded`
  for spot) is a refusal with nothing wrong with the sleeper, so a resume it refuses never ends one: the sleeper stays asleep and
  counted, and the job is owed a cold launch. Unlike capacity it is the region's and the instance family's bucket's, not a zone's
  or a type's (the standard bucket holds A, C, D, H, I, M, R, T, Z; G and VT share one; others have their own), so it cools the
  whole bucket in the region for 10 minutes, not one pool: `Draw` and the spread refill pass over every zone and type of it, and a
  CreateFleet refused for it, as the call's error or as the fleet's, stops the rest of that refill in the region's bucket. An
  on-demand machine placed in the region ends the cooling at once (spot has its own quotas, so a spot one does not). Counted as
  `ResumeQuota`, not as a fallback, and logged as `launch refused for the account's quota` and `quota cooled`, at warning level
  with no notification. A quota hit also refuses the cold launch the job is owed; that is the quota's to raise or its running
  machines' to end, and every tick asks again.
- **Drawable.** `asleep` (and `HibernatedMachines`) is every machine a listing shows stopped. `/state`'s `drawable` and
  `drawable_types` (each of the size's types, at 0 too), and `DrawableMachines` by `Set` and by `Set` and `Type`, are the
  ones `Draw` would take now, by its own rule: less those past their age that wait for the ending cap and those of a
  cooling pool, whatever the draw switch, and none while the set is past the hard stop or not yet listed in every
  region (`Draw` takes none then). A reserve's readiness for a wave is read from these. The refill counts every
  machine asleep as held: a cooling pool's sleeper is sound, and a replacement could not be asleep before the pool warms
  (its launch and EC2's first-launch wait), so surplus would end the replacement once the pool warmed.
- **Draw switch.** `POST /override?set=<set>&draw=off` (on the admin port, logged as `pool` and `max` are) stops a set's
  resumes: every deficit is then a cold launch, which may take any zone and type, while the pool sleeps on (its age and
  release still end machines) and its refill goes on. `draw=on` resumes again. It is the burst revert's switch: it keeps
  the pins (raising them forced a mass resume into a type with no capacity, Nov 28 17:23Z). `/state` shows `draw: false`
  while off, and `HibernatedDrawOff` is 1. Like a pin it lives in memory: a listener restart turns draws on again. A set
  that keeps no pool ignores it.
- **Spread** (`sizes.<label>.hibernated_types`). Unset, the pool is launched as the running machines are, the size's types in
  order: in practice its first type alone. Set to some of the size's types, each refill puts each machine in the (type,
  zone) pool holding the fewest of the pool's machines, skips cooling pools, and cools a pool CreateFleet starts fewer in
  than asked, so one zone's or one type's shortage costs a share of the pool, not all of it. Each type launches from its
  own hibernated template, at the size's `hibernated_mbps`.
- **Cost.** A hibernated machine costs its root only (about $0.069/h for 128 GiB at 1,000 MiB/s); the spend counts it so.
- **Size.** The reserve keeps a sleeper asleep for the next job only while the draws of one refill fit in it: a drawn sleeper's
  replacement is asleep after its boot, EC2's not-ready-to-hibernate window (about +121 to +154 s after launch) and the
  hibernation, 3.2 minutes at the median of the day and, in the Nov 28 wave, 5 at the median and 7 at the p90 (the parks come in
  bursts, one for each retry of the not-ready ladder). `hibernated` is the most sleepers out at once plus one, with a margin:
  superci-4cpu 300 (261 + 1, +14%; the 180 it had went to 0 asleep at 22:58Z). A sleeper is its root only, 0.063 USD an hour for
  76 GiB at 1,000 MiB/s. `autoscale` would size it from one minute's burst, at most 105 an hour, which is under a refill's
  several minutes, so superci-4cpu stays out of `autoscale.sizes` until it sizes the reserve by the refill's lag. superci-2cpu's
  routed reserve is 1,130 m8a.large sleepers at 250 MiB/s (987 + 1, +14%), about 0.012 USD an hour each and 328 a day in all. No
  2 vCPU job runs on superci yet, so its draws are Blacksmith's 2 vCPU job starts of Nov 27 18:42-18:48Z, the busiest window found
  that week: 317 a minute at the most, against at most 70 jobs running at once, since each takes a machine for seconds. That is a
  floor (jobs of runs created before the window are not in it); the readiness check derives the need again from the size's own
  hand-offs once it routes.
- **Metrics** (only for a set that keeps a pool): `HibernatedTarget`, `HibernatedMachines`, `HibernatingMachines`,
  `HibernatedBooting`, `ResumingMachines`, and each minute's `Hibernations`, `HibernationFailures`, `Resumes`,
  `ResumeFailures`, `ResumeLate`, `ResumeICE`, `ResumeQuota`, `ResumeFallbacks` (failed and late, not ICE or quota) and the `ResumeLatency` histogram.
- **Off.** Every listing asks for stopped machines too. When a set keeps no pool (`hibernated` 0, or past the hard stop),
  each stopped pool machine is ended on that tick ("its set keeps no hibernated pool"). A stopped machine without the
  `superci-pull-hib` tag is left alone and named in the log.
- **Routed and unrouted** (`deploy/override.routed.json`). The reserve is sized for the jobs superci takes. While no megpt-mono job
  routes to superci (`SUPERCI_JOBS` unset) `deploy/override.json` ships `hibernated` 0 for both sizes: the 420 sleepers of the routed
  sizing (300 superci-4cpu, 120 superci-8cpu) cost about 27 USD an hour in volumes for no job, and the first release at 0 ends them
  all (`backSurplus` ends every sleeper when the target is 0). `deploy/override.routed.json` holds the routed config whole, and the
  sizing and spread tests (`shipped_reserve_test.go`, `shipped_spread_test.go`) read it, so the reserve's size stays pinned while it
  is off. `shipped_routing_test.go` holds the two files to differing only in a size's `hibernated`, `hibernated_types` and
  `hibernated_mbps`, and the shipped reserve to none or the routed one exactly. An unrouted release keeps the pool's launch templates
  (`<deployment>-<size>-hib-<type>`): their types are still launched, so `templates.sh retire` refuses to delete them, and the
  listener reuses them at the turn-on; `verify-release.sh` notes each as kept and passes. **Restore it in the release before the
  re-route**: copy those keys of each size from `deploy/override.routed.json` into `deploy/override.json`, release, and wait for the
  pool to fill (the machines take about 3 to 7 minutes each to boot and sleep) before `SUPERCI_JOBS` is set. Until a resumed machine stops stalling against GitHub, the re-route goes live without it: the reserve
  stays 0 and autopool's cold top-ups serve the jobs (The running pool follows demand, below). A size the routed file
  names and the shipped file does not (superci-2cpu) is not turned on: the listener runs it as `config.json`'s scale set, which
  ci-cache-warm's superci legs use. Making it a dispatch set deletes that scale set, so it is turned on in the release of its
  cutover: register its identities parked (Identity hosts), copy its entry from `deploy/override.routed.json` into
  `deploy/override.json` (with its reserve keys, or with none of them to turn it on unrouted), release, then relabel the identities
  to its label.
- **Age asleep** (`hibage.go`). A machine asleep for too long, or on an old release, or of a type its set no longer launches (a
  config release that drops a type: its pool has no template to compare), is ended ("it slept past its maximum
  age", or "it slept on image ...") and the pool refills it. Its age is its root volume's attach time (DescribeInstances'
  `BlockDeviceMappings`), which a stop and a start do not move, so it is the first launch's whether this process launched
  the machine or adopted it after a restart. Each machine's limit is its own, from a hash of its instance id, in an hour that
  ends 15 m 30 s under `max_age_hours`, and no later than 8 h. The margin is the resume's 30 s and 15 minutes of grace: a
  machine resumed within its limit has at least that long to take a job before `Reconcile`'s `waited past its age` can end it.
  It is not how long an idle machine waits: the agent's 900 s `wait_window` bounds only the time without a connection, and a
  connected machine (pinged every 20 s) waits until surplus or `Reconcile` ends it. A `max_age_hours` under 31 minutes leaves
  half of it as the grace instead. With
  `max_age_hours` 8 that is [6 h 44 m 30 s, 7 h 44 m 30 s), so a pool filled at once does not end at once. At most H/30
  machines of a set end a minute (at least 1), and none in a set's first minute (the window is in memory).
  Only a machine asleep ends this way, never one awake or going to sleep, and `Draw` never resumes one past its age. A
  machine on an image other than the region's pin, or a launch template version older than the set's, is ended the same
  way, so a release takes the pool over in about 30 minutes; until it is ended it is still resumed, after the fresh ones.
  A release that cannot hibernate does not drain the pool: until a machine of it is asleep at most 3 old machines are ended
  for it (the probe, counting the slots left open), and none while the breaker is open or the pool is unproven. Machines
  past their age end regardless.
  Metrics: `HibernatedExpired`, with `HibernatedExpiredAge` and `HibernatedExpiredImage`. The admin snapshot's `expiring`
  is the machines asleep that wait for the cap.
- **Limits.** A machine asleep also ends past its life, but the age above comes first.

### Autoscaling

`autoscale.sizes` names the dispatch sizes the listener sizes from their own jobs instead of a pin (`autoscale.go`). It ships
empty: every size runs as before, and a size it does not name is untouched. Turning it on is a config change
(`deploy/override.json`: `"autoscale": {"sizes": ["superci-8cpu", "superci-4cpu"]}`, and for superci-8cpu
`"hibernated_mbps": 250`).

- **The profile.** Every `refresh_minutes` (60) and at start the listener reads its own metrics for the last `days` (7): the
  minute's `Heartbeat` and each set's `QueueWait` `SampleCount` (one a job handed out) at 60 s (`cloudwatch:GetMetricData`, in
  `deploy/listener-policy.json`). A minute with a heartbeat and no `QueueWait` handed out none; a minute without one is not
  known. For each hour of the day, each day gives the share-weighted quantile of its 60 minutes (the count `c` such that
  `floor_quantile` of the hour's jobs came in minutes of at most `c`: 13 legs that arrive together meet a burst of 13, though
  most minutes hand out one or none). The hour's floor is the median of the days' values at `floor_quantile` (0.67): a typical
  day, which one day's merge-queue storm does not set. Its reserve is the largest at `reserve_quantile` (0.99): a burst any day
  saw, since a sleeper costs its volume only. With fewer days of data the profile uses the days it has; an hour no day was
  published in keeps the static config (`pools.<label>.floor`, `hibernated`). A read that fails keeps the last profile, and
  before the first one every hour is static. The admin snapshot shows the profile; the log prints it on each read.
- **The running pool** is PoolRule's burst within the hour's floor and cap, as before, with each known hour's floor the
  profile's (at most that hour's cap), and the next hour's within `lead_minutes`. No job in the window is still a pool of 0.
- **The reserve** (the hibernated pool) is the profile's for the hour, within lead the next hour's too, at most `hibernated`,
  and none once the set has had no job for `quiet_minutes` (120, timed from the start after a restart). `ReserveTarget` is
  published each minute. `hibernated` is now the reserve's cap.
- **A resume is for a job that would wait.** Plan draws sleepers only for the jobs waiting that no machine reaches sooner than
  a resume (one on `/work`, resuming, or booting and due within 20 s by the set's launch time); the running pool's own
  replacements launch cold. With autoscale off every deficit draws a sleeper, as before. Each draw launches a refill that boots,
  waits for EC2 to take its hibernation and hibernates, about 158 s of an on-demand machine (Nov 28 16:47-17:05Z: 24 pool
  machines awake on average for 9.2 refills a minute), where a cold replacement only boots.
- **Idle machines end; they do not go back to sleep.** A running machine past the pool ends within 20 s (surplus), as before.
  The replay put a resumed machine back in the reserve instead while it was short, and it never was: the reserve refills
  in minutes and the pool shrinks only after its 5-minute hold. Launching the running pool from the `-hib-` templates so every
  machine could sleep cost about 9 USD a day more for that. A running pool that sleeps between bursts misses Blacksmith's
  queue wait on a quiet day (p90 6 s, Nov 28; a resume is 10.6 to 21 s).
- **The reserve's disk.** `hibernated_mbps` (125 to 1,000; 0 is 1,000, with 4,000 IOPS; below it 3,000 IOPS) is the
  reserve's root throughput. At 250 a resume takes about 21 s, not 10.6, and a sleeper of superci-8cpu costs 0.021 USD an
  hour, not 0.069. The replay moved no day's p90 and about 80 USD a day (superci-8cpu) came off; only quiet hours' p90, whose
  legs wait for a resume at either speed, rose from about 13 to 23 s. superci-8cpu's jobs run on 250 MiB/s anyway; superci-4cpu
  keeps 1,000, which its jobs need (The root volume, below).
- **Pins** stay: `/override?set=&pool=` sets an autoscaled set's running pool until the config changes, and not its reserve.
  A size `autopool.sizes` also names takes its running pool from autopool's rule (The running pool follows demand, below).
- **Replay** (Nov 27 and 28, both sets, @50 and 100%; `v4/prauto/PROOF.md`): against today's pins (60 and 90) the week of 5
  Fridays and 2 Saturdays costs 26% less at @50 and 9% less at 100%, and 28% and 23% less than the #98 sizing, with p50 and p90
  within 1 s of Blacksmith's every day. It is still 5 to 8 times Blacksmith's billed $/job: one on-demand m8azn.3xlarge
  boot and job alone is 1.9 times what Blacksmith bills for the job, and Blacksmith's quiet-day p90 of 6 s takes a ready
  pool, not a reserve.

### The running pool follows demand

`autopool.sizes` names the dispatch sizes whose running pool the listener sizes from their own recent jobs, in place of
an operator's pin (`autopool.go`). It is empty in `config.json`; `deploy/override.json` and `deploy/override.routed.json`
name `superci-4cpu` and `superci-8cpu`.

- **Why, with no reserve.** Only a machine resumed from hibernation stalls against GitHub (the Nov 29 burst lab: a guest
  NAT/conntrack fault, fixed apart). A cold launch and a pool machine that never slept do not. So the shipped reserve stays
  0 for both sizes, nothing resumes, and the running pool is topped up by cold launches (about 41 to 54 s to its first
  /work). The pool has to lead demand by that boot.
- **Need.** Every 15 s, the set's jobs of the last `window_minutes` give, for each job, how many jobs arrived within the
  set's launch time up to and including it (the 90th percentile of its last 64 launches; with no reserve every launch is
  cold, so this is a cold boot). Need is that count at `quantile`: the pool that gives that share of the window's jobs a
  ready machine, since each job's own replacement launches cold and is ready one launch time later. It is
  `meter.burst`'s count without its hold.
- **Per size.** The rule is quantile 0.95 over 30 minutes; `by_size` tunes one size's `quantile` and `window_minutes`
  over it. `superci-4cpu` ships 0.90 over 30 minutes and `superci-8cpu` 0.95 over 30 (Nov 29: the idle-cost replay; 0.95/30 and 0.99/60 before).
- **Up at once.** A pool short of need is raised to it on that tick.
- **Down with hysteresis.** The pool falls only once need has stayed below it for `down_after_seconds` (300; 900 before Nov 29), and then by
  at most `down_step` (25%) of itself, at least one machine, every `down_every_seconds` (60). It never goes below need.
  The gaps between one push's runs and the tail of a queue therefore do not flap it. Each machine ended and launched
  again costs a boot for nothing. From 40 machines with no job coming, the pool is 30 after 5 minutes and 9 after 10 (300 s; with 900 s it was 15 and 20).
- **Idle.** `idle_after_seconds` makes the pool 0 once the set has had no job for that long. It ships at 0 (off).
- **Bounds.** The pool stays within `pools.<label>` for the hour. The floor counts only while a job came within the
  window, and a lowered cap bounds the pool on the next tick.
- **Spend.** At the cap the pool is 0 and only the jobs superci already holds get a machine; past the hard stop nothing
  launches and the idle pool ends as surplus (`desired`, `Deficit`). The rule goes on measuring, so the pool returns
  when the cap lifts.
- **Draws.** A size autopool names takes autoscale's draw rule (`toResume`): only a job that would otherwise wait
  resumes a sleeper, and the pool's own top-ups launch cold. With the shipped reserve of 0 there is no sleeper. With the
  routed reserve, `draw=off` still stops every resume and autopool never turns draws on.
- **Launches.** A top-up is a cold launch round like any other: the region weights and `on_demand_weights` split it.
- **The reserve is untouched.** It is `sizes.<label>.hibernated`, or autoscale's profile when `autoscale.sizes` names the
  size too. If a size is in both lists, autopool sets its running pool and autoscale its reserve.
- **Scale-down never ends a machine mid-job.** The pool is only a target. `surplus` ends machines with no job (booting
  or waiting) that have been past desired for 20 s. Desired always counts every job waiting or running.
- **Pins still win, and restore main's behaviour.** `POST /override?set=<set>&pool=<n>` sets the pool over the rule, for
  an emergency, until the config changes or the listener restarts (`pool=-1` drops it). While a set is pinned it has
  main's pool and main's draw rule: the pool is the pin, and with a reserve its whole shortfall resumes sleepers
  (`toResume` tests `pinned`). The rule goes on measuring under the pin, so `pool=-1` returns at once to what demand asks
  and to autopool's draw. A pin does not remove `autopool.sizes` from the config: that still takes a release (the
  override is baked into the image), and a restart drops the pin and returns the set to the rule. The snapshot shows
  `follow: true` for a followed set, pinned or not.
- **Restarts.** The pool is carried like a burst: the next listener holds it for its first window. Machines a restart
  adopts as running count toward it, so it launches only what the pool still lacks.
- **Replay** (`v4/autopoolboth/replay`; `replaycal`'s calibrated mechanics on #113's week of 5 Fridays and 2 Saturdays,
  reserve 0, the launch time a cold boot's p90: 53.8 s for 8cpu, 45.3 s for 4cpu; mean of seeds 1 to 3):

  | size | rule | p90 | p99 | Fri / Sat p99 | idle: machine-hours, $ | $ a job | ratio to Blacksmith's $/job |
  |---|---|---|---|---|---|---|---|
  | superci-8cpu | pin 30 | 45.5 | 52.2 | 52.3 / 48.9 | 3,600 h, $1,753 | 0.0272 | 1.50x |
  | superci-8cpu | 0.95 over 30 m (#113) | 3.3 | 42.8 | 40.5 / 51.7 | 8,374 h, $4,077 | 0.0439 | 2.42x |
  | superci-8cpu | 0.99 over 60 m (shipped until Nov 29) | 3.3 | **26.5** | 21.6 / 50.6 | 11,234 h, $5,469 | 0.0537 | **2.96x** |
  | superci-4cpu | pin 25 | 36.4 | 43.1 | 43.3 / 41.1 | 3,557 h, $1,469 | 0.0401 | 2.66x |
  | superci-4cpu | 0.95 over 30 m (shipped until Nov 29) | 3.3 | **40.1** | 39.8 / 41.2 | 7,496 h, $3,095 | 0.0653 | **4.33x** |
  | superci-4cpu | 0.99 over 60 m | 3.3 | 35.1 | 33.6 / 37.6 | 9,935 h, $4,103 | 0.0807 | 5.35x |

  Shipped from Nov 29: 0.90 over 30 m (4cpu) and 0.95 over 30 m (8cpu) with `down_after_seconds` 300, from the idle-cost replay
  (v4/idlecost: full-move 4+8 $0.0304 -> $0.0257 a job; queue p90 1.7 s / 0.1 s on a median day, 8cpu p99 12 -> 24 s).

  - With no reserve a job that finds the pool empty waits a cold boot, so the tail sits near one boot. On superci-4cpu it
    is a few bursts larger than any of the hour before (17:54Z's 497 jobs on a Friday, twice its hour's peak): no
    reactive window leads them, and 0.99 over 60 minutes buys 5 s of p99 for 1.0x more. superci-8cpu's tail answers the
    longer window.
  - The pins cost less but are slower than Blacksmith at p90 (its queue p90 is 19 s on a Friday's 8cpu, 178 s on 4cpu).

## Hydration

A machine idles in its set's pool until GitHub hands it its one job. With a manifest for its label, it spends part
of that time unpacking main's caches, so the job's setup takes them with a rename instead of a download and an untar.

- **What.** `bin/hydrate/<label>.json` in the region's cache bucket (the machines' role reads only `bin/` and `v1/`).
  An entry is a cache entry's whole identity: its scope, its version and its key. `key` is a restore key (`*` stands
  for any run of characters) and `paths` are the lines of the cache action's `path` input, as a job passes them: the
  version is `sha256(paths + compression + "1.0" joined by "|")`, as `@actions/cache` makes it, and `compression` is
  `zstd-without-long` on the runner image (read off main's bucket: the git seed's `.git` is version `e147b628…`). The
  machine lists that version's keys under the restore key's literal prefix, in each of `scopes` in order (as a job's
  restore reads its own scope and then main's), and takes the newest match. `checkout` also checks out the git work
  tree of the entry (a seed of `.git`), so a checkout over it writes only what its commit changes.

  ```json
  {"repository": "1351063449", "scopes": ["refs/heads/main"], "workspace": "/home/runner/_work/megpt-mono/megpt-mono",
   "entries": [{"key": "git-seed-v1-Linux-X64-", "paths": [".git"], "checkout": true},
               {"key": "bun-modules-v1-Linux-X64-bun*-aura-hono-api-scripts-on-", "paths": ["aura-hono-api/node_modules"]},
               {"key": "bun-modules-v1-Linux-X64-bun*-aura-hono-api-mind-scripts-on-", "paths": ["aura-hono-api/mind/node_modules"]},
               {"key": "mind-python-v1-Linux-X64-", "paths": ["/home/runner/_work/_temp/harness-python"]},
               {"python": "3.13"}]}
  ```
  `python` installs that CPython into the machine's tool cache as actions/setup-python would, so a job's
  setup-python of that version finds it. Every scope must be the default branch's: only main's jobs write it, so no
  PR's save can become what another machine's job starts from. `pullcache hydrate` refuses any other scope unless
  `PULLCACHE_HYDRATE_ANY_SCOPE=1`, which only a dev listener's A/B sets.
- **When.** `boot.sh` registers the machine's runner at once (launch to runner online is what a plain machine's is)
  and starts `pullcache hydrate` beside it, in its own process group, as the `runner` user (`setpriv`, which execs in place, so the group stays whole), for at most 100 s. Hydration
  never gates registration and a failure of it never blocks the machine. Each entry is unpacked in
  `.tmp-<version>-<key>/` and renamed into place whole, so a job sees all of an entry or none of it, whenever it starts.
  `<root>/.hydrated.json` says what became of each entry, how long it took and whether it was stopped. When the
  listener keeps the job timeline's spool of marks (`/run/superci-marks`), the machine posts `hydrate.start` and, when
  hydration ends on its own, `hydrate.done` with `<entries ok>/<entries>:<MB>MB` as its value; a start with no done and a
  `job.running` is a hydration the job stopped.
- **Stop.** `hydrate-stop.sh` ends the whole hydration group (SIGTERM, then SIGKILL after 2 s) as soon as the runner
  takes its job: `boot.sh` runs it, as the runner's user, on the runner's `Running job:` line. The runner's
  `ACTIONS_RUNNER_HOOK_JOB_STARTED` runs it again, which is too late on its own: the hook runs after "Set up job", which
  a running pre-read slowed from under 1 s to 19 s (Nov 26, canary 4). So hydration never competes with the job for CPU or disk.
  The job takes the entries already in place and restores the rest itself. A hydrator that already ended leaves the hook
  nothing to do.
- **Pre-read.** A volume made from the image's snapshot is restored as its blocks are first read: a first read costs 5 to
  16 ms (60 to 200 IOPS at one at a time) where a restored block costs 0.5 ms, and libLLVM's 123 MB took 0.3 s or 3.6 to
  9.2 s. When hydration ends (or at once with no manifest) the same process reads the root's snapshot-backed part, the
  29 GB the root had before it grew, with `fio` at 32 reads in flight: 120 to 140 s at the volume's 250 MB/s. It costs
  nothing (EBS reads are free), and 85% of jobs start on a machine older than that (Nov 26, 1,042 jobs: p50 303 s). On
  machines that had finished it, first reads ran at 1,600 to 2,100 IOPS, libLLVM took 0.18 to 0.34 s and 1 GiB read one
  request at a time took 3.2 to 3.4 s (3.1 s or 20 to 27 s without). The stop's removal of the pid file ends the read
  within half a second of the runner taking its job, so a job that starts first never shares its volume with it. The machine posts `preread.start`
  and `preread.done`, with `full` or `stopped` as its value.
  EC2's `VolumeInitializationRate` (100 to 300 MiB/s in the launch template, which RunsOn's snapshot accepts) ends
  no sooner (128 s at 200 MiB/s, 85 s at 300) and bills $0.0024 or $0.0036 per GB of the snapshot's 26.9 GB on every
  machine: $0.065 to $0.097 each, about $9,300 a month at 4,800 machines a day. It also did not speed first reads before it finished. Fast snapshot restore
  on a copy of the snapshot is $0.75 per AZ-hour (9 AZs: $4,860 a month) and its credit bucket for a 30 GiB snapshot
  refills 10 volumes an hour per AZ.
- **Read set, instead of the pre-read.** A size with a read set (`readsets/<label>.list`, released as `bin/warm/<label>.list`
  in the cache tree) reads only the image files its jobs were recorded reading, 64 at a time through the page cache, before
  the hydration starts. It skips the pre-read, the walk and the one-file-at-a-time warm, then starts dockerd. A unit-tests
  shard read 1.2 GB of the snapshot's 25.0 GiB of blocks. On 15 fresh m8azn.3xlarge and m8a.2xlarge machines its list took
  1.0 to 6.8 s (p50 2.2 s), against 270 s for the pre-read on the same volume and 172 s p50 in production (Nov 27). The
  machine posts `readset.start` and `readset.done` (`full`, `full:missing` when some paths are not in the image, or
  `stopped`). A path the image lacks costs one failed open; a file outside the list reads cold, as it would with no
  pre-read. A size without a list, or with an empty one, pre-reads as before; asking for its list costs one S3 GET.
  superci-4cpu's list is 3,372 paths: 3,108 from the 24 packed 4 vCPU unit-tests legs and 264 more from test-go. On its volume
  (60 GB, 1,000 MiB/s) the list took 1.0 to 1.5 s and the machine was warm 1.7 to 2.8 s after hydration began, against 30 s and
  54 s for the pre-read (n=3 each, Nov 28, with the 3,309-path list the previous image gave). test-go's first cgo compile took 10 to 11 ms with the list, 198 to 201 ms after the
  pre-read and 201 to 255 ms with the unit-tests list alone.
  superci-2cpu's list is 2,197 paths (2,074 of them in superci-4cpu's too): megpt-mono's 2 vCPU job commands run by hand on one fresh
  m8a.large of the pinned image (no runner: the runner's own 98 files are superci-4cpu's recording of them), Nov 29.
  [tools/readset](tools/readset/README.md) records a list and proves that it holds only the image's files.
- **Pin.** A job that pushes memory out (megpt-mono's `model-surface.guard.test.ts` grows to 6.5 GB on a 16 GB machine)
  takes the hydrated checkout out of the page cache: its files were written once at boot and not read since, so they go
  first, and a later scan of its 10,000 small files reads the volume one 4 KiB block at a time (0.56 ms each). In a replay of
  unit-tests shard 11 the cache fell from 10.1 to 3.3 GB and `instant-env-premise`'s scan took 4.8 to 5.2 s against its 5 s
  timeout. Right after `pullcache hydrate` (before the pre-read), a machine with 15 GB or more starts `pullcache pin <the
  checkout's work tree>`, which `pullcache hydrate` names in its `checkout <dir>` line. The pinner reads every regular file under the
  tree except `node_modules` and what is in `.git` but its index, maps each and `mlock`s it, and holds the locks until
  the machine powers off: 53,445 files and 672 MB took 0.64 s and 0.8 GB of memory, and the scan then took 0.34 s or less
  with no disk read. A cap (`-max-bytes`, 2 GiB of file data, and `-max-files`, 400,000) stops it, and its one summary line
  says so. It runs as root in its own session (`setsid`), so the job-started hook, which ends the hydration's group, leaves
  it be, with RLIMIT_MEMLOCK raised for it alone; `vm.max_map_count` is 1,048,576 in `99-superci.conf` for its maps. The machine
  waits up to a second for the summary and posts `pin.done` with `<files>:<MB>MB` as its value (`:capped`, `:stopped` or
  `:failedN` when it did not lock everything; `late` with no summary in a second, `failed` when the pinner died). A pin that fails changes
  nothing for the job. A machine of less than 15 GB pins nothing: it cannot spare the memory.
- **Burst.** An entry is read in ranges of 64 MiB, three ahead, and each machine waits a random 0 to 3 s before its first
  read: a thousand machines make about 16 requests per GB each to one prefix, not 64.
- **Where.** `/home/runner/hydrated/<version>/<key>/`, in which that directory stands for `/`: an archive's files are
  where actions/cache would restore them, under that prefix. The runner's `.env` gives every job
  `SUPERCI_HYDRATED=/home/runner/hydrated` (set whether or not a manifest exists, and empty without one). A job takes a path P saved
  from the path set `S` under key K by `mv $SUPERCI_HYDRATED/<version of S>/K/P P`, where it computes the version as above from
  the same `path` lines its own restore passes, and restores as before when it is not there (megpt-mono's `bun-install`,
  `mind-python-env` and lint-test-backend's git seed steps do).
- **Why it is safe.** It reads only S3, with the machine's read-only role, and only the manifest's scopes: main's
  entries are written only by main's jobs (the broker's per-job credentials), so nothing a pull request's job writes
  is hydrated anywhere. What a machine hydrates serves its one job; a machine runs one job, ever (Invariants).
- **Cost.** None at registration. A job that lands before an entry is in place restores it as it did. S3: about 1 GB of
  GETs per machine (gateway endpoint, no transfer charge).
- **Turn it on.** `aws --profile ci-runners s3 cp manifest.json s3://superci-pull-cache-243891825325-<region>/bin/hydrate/<label>.json`
  for each region; machines launched afterwards hydrate. It needs this branch's listener (the label and the hook in each
  set's user data) and its `pullcache` in `bin/`.
- **Turn it off.** Delete `bin/hydrate/<label>.json`; machines launched afterwards hydrate nothing. A job on a machine
  that hydrated nothing restores as it did.

## Identity hosts

The identity plane takes jobs without spending a registration on each. GitHub caps registrations at 1,500 in 5
minutes for the organization, and at peak the fleet already reaches it. An **identity** is a classic runner registered
once (`config.sh --disableupdate --no-default-labels`, one label) whose `bin/Runner.Worker` is the shim, which hands
each job to a fresh machine. Its listener runs on an **identity host**, and no job code runs there. The identity's
`.runner`, `.credentials` and `.credentials_rsaparams` never leave the host and S3.

- **Sizing.** Peak concurrency per size (Blacksmith, Nov 23-26) at 2/4/8/16/32 vCPU is 146/427/346/71/38. With 1.5x
  headroom that is 220/640/520/110/60, or 1,550 identities. Measured on the lab host after 3 jobs each, a default
  listener grows from 36 MiB private to 74-106 MiB. With the GC settings below one held 46 MiB, so the budget is **64 MiB
  private per identity plus 60 MiB shared per host**: 1,550 identities are about 97 GiB. That is two `r7i.4xlarge`
  (128 GiB each, 48 GiB of listeners apiece, and either one alone could hold all 1,550 while the other is replaced),
  on demand, in two AZs. Four `r7i.2xlarge` cost the same and cut a lost host to a quarter of the plane instead of a
  half, but need four AZs, so `up` defaults to the larger type and takes `--type` for the other.
  `identity.sh status` reads the real figure (Private_Dirty of each `Runner.Listener`, and how many are over 64 MiB).
- **Memory.** Each identity's unit `superci-id@<name>` sets `DOTNET_gcServer=0 DOTNET_GCgen0size=0x200000
  DOTNET_GCHeapHardLimit=0x6000000 DOTNET_TieredPGO=0 DOTNET_TC_QuickJitForLoops=1 DOTNET_GCConserveMemory=7` and
  `MemoryMax=192M`, with `Restart=always` and `RestartSec=5`: a listener that leaks is restarted, not left to starve the host.
  An identity GitHub has removed stops at `StartLimitBurst=10` in `StartLimitIntervalSec=600`, not crash-looping. The
  unit keeps systemd's default `KillMode`: a stop or restart takes the listener and its shim down together, so two
  listeners never share credentials, and a shim that dies alone loses no job (its machine renews the job itself).
- **Where an identity lives.** Identity `i` (the number in its name) is on the host of `IDENTITY_AZS[i mod n]`, whichever
  hosts are up. Its files are in `s3://superci-pull-identities-<account>/<deployment>/hosts/<az>/<name>/`, SSE-KMS under
  the customer-managed key `alias/superci-pull-identities` (made once by `up`; its policy names only the identity role,
  to encrypt and decrypt through S3, and the operator, to administer). The hosts' root volumes are encrypted. A host that
  replaces another in the same AZ restores that share at boot and registers nothing.
- **Who may read them.** The host's role `superci-pull-identity` may read and write that prefix and read the released
  shim and `bin/RELEASE.json`, and put metrics in the `superci-pull` namespace (`cloudwatch:PutMetricData` with that namespace
  as its condition), nothing else (`identity-policy.json`; its KMS statement is that one key, for objects of
  that prefix only). The bucket policy
  (`identity-bucket-policy.json`) blocks public access, refuses a put that is not SSE-KMS or not the role's, refuses a
  read that is not the role's, and refuses a delete that is not the operator's. The host starts a shim only if its
  sha256 is the one `bin/RELEASE.json` names, as the listener does for its own binary.
- **The image** is the machines' (our copy of a `runs-on-v2.2-ubuntu24-full-x64` build, the AMI id `config.json` pins for the region, as `identity.sh` reads it), so the runner is
  the same version. IMDSv2 only, hop limit 1. Tags: `superci-pull-role=identity`, `superci-pull-deployment`,
  `purpose=superci-pull`, `Name=superci-pull-identity-<az>`. The shim's `/shim` endpoint serves only an instance with
  the first two.
- **Self-healing.** Each AZ's host is the one instance (min = max = desired = 1) of an Auto Scaling group
  `superci-pull-identity-<az>`, from a launch template of the same name that carries the host's whole configuration and
  its user data (the gzip'd `identity-host.sh`, the pin, the key). EC2 replaces a host that is terminated or fails its
  status checks, and the group is set to terminate before it launches (`MinHealthyPercentage=0,MaxHealthyPercentage=100`),
  so the old host is ending before the new one starts. The replacement boots from the template exactly as `up`'s host did:
  it restores its AZ's share from S3 and registers nothing. Measured Nov 27 for a planned rebuild of a 295-identity host:
  terminate 34 s, launch +16 s, restore 213 s, GitHub online within 20 s after it, 284 s in all, the other AZ's host
  carrying the peak meanwhile (the 2x sizing above). Nothing is rolled by hand and nothing alerts by ruling.
- **A host that runs but whose listeners do not.** `superci-id-health.timer` runs `superci-id health` every 30 s, in the
  manner of the listener's `health.sh`, and judges nothing before the host is 15 minutes old (a restore takes minutes).
  **Healthy** is: boot finished (`/run/superci-id-ready`), every identity of the AZ's share stored in S3 restored on the
  host, and every listener running but one in fifty (rounded down, so none under 50 identities: an identity GitHub removed
  stops at its start limit). A host that is not healthy for 60 s is **revived** once per episode: boot is run again as a
  process of its own (so its errexit applies; it removes the ready file first and touches it only once every stored identity is
  restored and started, so a boot that fails leaves the host not ready), or, when all are restored and too few run, every unit
  is started. If it is still unhealthy 120 s after the revive ends (and the host is 20 minutes old) it **stops every
  listener**, so the host that goes holds no session at GitHub while its replacement boots (the group does not wait for the
  old instance's shutdown), then marks its own instance Unhealthy (`autoscaling:SetInstanceHealth` on
  `superci-pull-identity-*`, the role's one non-S3, non-KMS statement; `--no-should-respect-grace-period`), once, and its
  group replaces it. The health unit may run 2,700 s: its revive reruns boot, which restores 1,550 identities (a host alone
  after the other AZ's is lost) in about 1,120 s (213 s for 295, extrapolated), twice that. A boot or register
  that holds the host's lock is busy, not sick, until a **boot** has held it for 40 minutes (boot writes its start to `/run/superci-id-booting`; a boot an operator runs on a host that has been up for days is not mistaken for one that never ends). Listeners are stopped, and the instance marked, only when it is in this AZ's group (the role may read its own group, `autoscaling:DescribeAutoScalingInstances`); a plain host's health check says so and stops nothing. Boot and `check` refuse a host that cannot read its AZ (`us-east-1[a-f]`), and `check` fails when the share cannot be listed in S3, so `up` adopts nothing it cannot verify. A host whose
  boot always fails (a shim the release does not name, say) is replaced again and again, no oftener than every 20 minutes: read its
  boot log, `/var/log/superci-id-boot.log`.
- **Hardened at boot.** The image leaves much of `/usr/share`, `/usr/local` and `/opt` writable by others (mode 777)
  and its runner tree the runner user's, so boot runs `superci-id harden` first. Instance Connect's key command and
  every directory above it become root's, writable by neither group nor others (sshd refuses it otherwise, so no
  operator could log in); then every path others may write, outside `/proc`, `/sys`, `/dev`, `/run` and sticky
  directories, loses group and other write, and the runner tree becomes root's. Boot fails while a path stays writable
  by others or the chain is not root's alone. A path writable by its group alone is left.

```bash
pull/deploy/identity.sh up us-east-1a                         # bucket, role, launch template, group of one, host (r7i.4xlarge; --type T for another); waits until it has restored its share
pull/deploy/identity.sh register 4cpu 100                     # superci-id-4cpu-0001 .. 0100, label superci-park
pull/deploy/identity.sh register --rate 0.25 4cpu 100 101     # the next hundred (the default rate; 1 a second at most)
pull/deploy/identity.sh relabel 4cpu superci-park superci-4cpu   # cutover of a size (after deleting its scale set)
pull/deploy/identity.sh relabel 4cpu superci-4cpu superci-park   # rollback (then recreate the scale set)
pull/deploy/identity.sh status                                # groups, hosts, identities per host, listeners, memory against 64 MiB, labels at GitHub
pull/deploy/identity.sh down us-east-1a                       # group to 0 and deleted, host terminated (not healed back); identities stay, `up` restores them
pull/deploy/identity.sh up --replace us-east-1a               # a plain host from before the groups: end it, then let the group launch (see below)
```

**`up` and the template.** `up <az>` makes or updates, each time and without change when nothing changed, the role,
key, bucket, the launch template `superci-pull-identity-<az>` (tagged `superci-pull-role=identity`, which the listener's
role may neither launch from nor change, as for its own template) and the group. The template's data is hashed into its
version description: the same data adds no version, changed data (the host script, the pin, the image, `--type`) adds one
and makes it the group's default. A running host is not touched by it: the next host the group launches takes it
(`down <az>` then `up <az>`, or terminating the host, takes it now). Pass `--type` again each time, or the next version
is the default type. `down <az>` sets the group to 0, ends the host and deletes the group, so nothing launches it again
(`deploy/down.sh` deletes the identity groups before it terminates every instance, too); the template stays.

**Adopting a host from before the groups.** Two Runner.Listeners on one identity conflict at GitHub (a session for the runner
exists already), so an AZ's old host and a new one must never restore one share at once. `up <az>` on an AZ
whose host is a plain instance (the `Name` tag, no group) therefore does not launch another: it makes the group empty
(min 0, desired 0, so nothing launches), **attaches the running host to it** (`attach-instances`), then sets min 1. The host
is the group's instance from then on, no identity goes offline and nothing is restored. Before that `up` runs `superci-id check` on it (the same rule as the health check) and **refuses** to adopt a host that is not healthy: the health timer it is given would revive, then replace, a live host. Make it healthy (`sudo superci-id boot` on it restores and starts what is missing) and run `up` again, or use `--replace`; `up` pushes it this checkout's
`superci-id` and installs its health timer (`superci-id install-health`). Run it one AZ at a time, `status` between. If the
attach is refused the host still runs alone and the group holds nothing: run `up` again, or `up --replace <az>`, which
terminates the plain host, waits for it to be gone, and only then lets the group launch its own (the identities of that AZ
are offline for the rebuild, 284 s as measured, the other AZ carrying the peak). The order **launch the group's host, then
terminate the plain one** is never used, however short: the new host restores and starts the share 213 s before the old
one is gone. `up` refuses outright while a group's host and a plain host of one AZ both exist (run `down <az>`, which ends
both, then `up <az>`). `up` has no way left to make a plain host: a group is how it launches one.

**What this does not cover.** A host that is impaired but still running when EC2 replaces it may keep its listeners
for the seconds before it is gone (terminate before launch holds for the group, not for a hung kernel); its replacement
then meets GitHub's session conflict on those identities until the old session ends. The health check cannot see a listener that runs and is offline at
GitHub (that is the `identity-none` and `identity-starved` alarms' to catch, from the listeners' sessions the hosts count, below).

**Who can take a job: the hosts count it, GitHub's runner list does not.** A listener takes jobs through the session it holds with
GitHub's broker, one long-lived TCP connection to port 443. GitHub's REST status of a runner (`online`/`offline` in
`orgs/<org>/actions/runner-groups/<id>/runners`) is a different thing: from 03:05Z on Nov 28 it read up to 620 of 620 identities offline while
their listeners kept taking jobs (superci-id-4cpu-0003 at 03:11, 03:13 and 03:20), so the listener's `IdentitiesOnline` read 0 and
`identity-none` rolled a live canary back. Every 30 s, in the health run, each host counts per size the `Runner.Listener`s of its
identities (the process of each `/opt/id/<name>`, by its working directory) with an `ESTABLISHED` socket to a remote port 443 (`ss -tnp`; loopback does
not count, nor does a process that is not the listener), and publishes the count as `IdentitiesPolling` (namespace `superci-pull`,
dimensions `Set` = `superci-<size>` and `AZ`) on its instance role: a value for every size the host holds, 0 when none has a session,
nothing when `ss` does not answer. The size is the one in the identity's name (`superci-id-<size>-<n>`); the label GitHub routes by is
GitHub's, so an identity parked under `superci-park` is counted for its size here: a host cannot see a label. The listener can: it lists the identities
group every 5 minutes and publishes `IdentitiesLabeled` per size, the identities that carry the size's label whatever their REST status (the labels are
what that list holds correctly; its status was what failed). Both alarms read the lower of `IdentitiesLabeled` and the polling sum, so all parked
reads 0 labeled and `identity-none` fires, and a relabel half done leaves `identity-starved` computed on the labeled half. `ss` shows another user's
process only to root: when it lists established sockets to port 443 and the process of none, `polling` fails (and publishes nothing) instead of
counting 0. `superci-id polling` prints the counts, `superci-id status` the `polling` line (`polling unknown` when it could not count), and
`identity.sh status` both the REST online count and the polling count per label (`unknown`, never 0, when a host could not count).

**Rollout order for the polling alarms.** The alarms read a metric only the hosts publish, so they go last: (1) `deploy/identity.sh up <az>` for each AZ
applies the role policy that allows `cloudwatch:PutMetricData` (without it the hosts' publish is refused and logged); (2) `identity.sh hpush` or `identity.sh status`
puts the new `identity-host.sh` on each host; (3) check that `identity.sh status` prints a `polling` count for every host (not `polling unknown`) and
that a health run has published, within a minute; (4) only then `deploy/alarms.sh`. It refuses to run unless `aws cloudwatch list-metrics --namespace
superci-pull --metric-name IdentitiesPolling` lists a series for every AZ in `IDENTITY_AZS` (default `us-east-1a us-east-1b`): an alarm made earlier would
read no data and stay OK. A first install, with no host publishing yet, runs `IDENTITY_ALARMS_UNPUBLISHED=1 deploy/alarms.sh`. A host AZ that publishes
nothing counts 0 in the sum (CloudWatch `FILL(series, 0)` on a series never published reads 0), so a size whose hosts are all down alarms.

**Registering.** Every registration spends the organization's cap, so `register` is bounded four ways:

- At most `--rate` registrations a second over all hosts (0.25 by default, never above 1): one identity at a time,
  each started at least `1/rate` seconds after the last. 1,550 identities take about 1.7 hours at the default.
- In leases of at most 20 (fewer at a low rate, so a batch fits the lease's 10 minutes), from the listener's
  `/identities/token`. Each lease is settled with the count made before the next is asked for. The listener grants
  at batch priority, never a token a waiting machine is owed. A registration starts only while its lease has longer
  to run than the registration may take (`REGISTER_TIMEOUT`, 180 s: its ssh, and `config.sh` inside it at 120 s);
  otherwise the lease is settled and a new one asked for.
- Identity `i` lives on `IDENTITY_AZS[i mod n]` (`us-east-1a us-east-1b` by default), whichever hosts are up, and
  `register` refuses while any of those hosts is down.
- One run at a time: `identity.sh` holds `flock` on `IDENTITY_LOCK`, and each host script holds its own, so two runs
  never delete each other's `.runner` or `.credentials`.
- Stopped by the first failure. A `config.sh` that exits non-zero (a 429 or `ConfigureTooManyRunners` in its log is
  named as GitHub's refusal) ends the command, settles the lease with what was made, and exits 1 naming the identity.
  A refusal is settled with `refused=1` (and `failed=<n>` for other failures), which halves the budget's rate and holds
  its asks as the listener's own refusal does, and the operator is told to wait 5 minutes, not to run it again at once.
  Otherwise run the same command again to continue: names already held, in S3 and at GitHub, are skipped, and one registered
  whose upload failed is stored without a new registration.
- Held back at peak unless `--peak-ok`: it waits (30 s a poll, 30 minutes at most) while the listener's `/state` shows
  the budget throttled after a refusal, the organization's rate unknown, or above 3.5 a second.

It prints the identities made, the time taken and the time the rest would take at that pace. `n` is at most 100 a
call and `first` defaults to the number after the highest identity of the size, so a later call continues a size.
The token goes from the listener's admin endpoint to the host's stdin, and to `config.sh` in its environment
(`ACTIONS_RUNNER_INPUT_TOKEN`): never in an argument, a file or the output.

**Cutover and rollback of a size.** Delete the size's scale set, then `relabel <size> superci-park superci-<size>`.
Rollback relabels back to `superci-park` and recreates the scale set. A relabel makes no registration: it is one
REST write per identity, at most one a second (60 a minute). It stops at the first 403 or 429, keeps the Retry-After
(the listener passes it on; 60 s when GitHub names none) beside the lock, refuses to start inside it, and resumes where
it stopped when run again. `/identities/labels` reads the runner first and refuses (403) any name that does not start
`superci-id-`, so a just-in-time runner is never relabelled.

**The listener's endpoints** (admin, localhost; from another host through `deploy/ssh.sh`):

```bash
curl -s -X POST 'localhost:8080/identities/token?n=20'          # {"lease","granted","token","expires","url","group","group_name"}
curl -s -X POST 'localhost:8080/identities/labels?id=<runner id>&labels=superci-4cpu'   # 204; replaces the runner's labels
curl -s localhost:8080/identities | jq                          # the group's superci-id-* runners, labels and status
```

`/identities/token` is a lease of `n` (1 to 100) at batch priority (`/lease`, above) and, when any is granted, a
registration token for the organization (`POST /orgs/<org>/actions/runners/registration-token`), after making sure the
runner group `<deployment>-identities` exists, open to the config's repositories only. A lease of nothing mints no
token. A token that cannot be minted gives the lease back. The token is never logged. With `"scope": "repository"` in
the config the token and the labels are the first repository's, and the group is the Default group (1).
`deploy/identity_test.sh` runs the scripts end to end against stubs of AWS, SSH, `config.sh` and these endpoints.

## Operate

```bash
pull/deploy/ssh.sh                               # a shell on the listener: a key made for this session (EC2 Instance
                                                 # Connect), from the admin address up.sh allowed; no key pair is kept
tail -f /var/log/superci-pull/listener.jsonl    # JSON events: message, fleet, register, ask, budget, state, retire, terminate
                                                # (also in CloudWatch Logs, group /superci-pull/listener, a stream per instance)
curl -s localhost:8080/state | jq               # budget, spend, and per set: ready, desired, live, idle, busy, issued, pool, orphans
curl -s localhost:8080/healthz                  # what the health timer checks (liveness: the reconciler finished a pass within 2 minutes)
journalctl -u superci-pull-health -n 20         # what it saw: failing for N s, restarting, asking to be replaced
```

**Run against ci-runners only.** An operator's shell may export keys of another account, and exported keys beat `AWS_PROFILE`, so
setting the profile proves nothing. Every script that calls AWS from a workstation checks the account first, through one function:
`require_ci_runners` in `deploy/account-lib.sh` (shell) or `require_ci_runners` in `tools/timeline/timeline.py` (Python). Each runs
`aws sts get-caller-identity`, and when the answer is not `243891825325` prints the account it got (never a key) and exits non-zero
before any other AWS call. A lab or one-off script does the same: `. pull/deploy/account-lib.sh; A="aws --profile ci-runners";
require_ci_runners` as its first lines (a script, not an interactive shell: it exits), or `timeline.require_ci_runners(["aws",
"--profile", "ci-runners"])` for Python. `deploy/account_guard_test.py` lists every script that calls AWS and fails one that does
not call it first; a script that runs on a machine under its instance role is on its exempt list, with the reason.
The check proves only the words a script will use, and the host's keys are the source of the `ci-runners` profile, so an entry point also
may not run a bare `aws`, an SDK, or a child that could read credentials (`go`, `crane`, `python3`, a repo script) with `AWS_*` in its
environment: such a child runs under `without_aws_env` (`deploy/account-lib.sh`; `timeline.without_aws_env()` for Python), and the same test
(`Structure`) fails an entry point that does not.

**Change pool sizes, caps or limits.** Change the override file, `deploy/override.json`, on main, and release (Release,
below; it checks the file with the new binary on the listener before it uploads it). Every field it names replaces the built-in one (`config.json`), and a `pools` or `sizes` entry replaces that
size's whole entry (name every field of it). A field the listener does not know, or an hourly array of other than 24
values, is refused. The instance fetches the file every minute and installs it only if it is valid (`sync.sh`); the
listener applies pools, caps, the registration budget, machine limits, the regions' weights and `on_demand_weights` within 30 s; sizes, splits, types, disks,
the set of regions, the deployment and its repositories apply at the next start (`sudo systemctl restart superci-pull`).

```json
{"daily_usd": 500,
 "pools": {"superci-4cpu": {"floor": [2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2,2],
                            "cap":   [40,40,40,40,40,40,40,40,40,40,40,40,40,40,40,40,60,60,60,60,60,60,60,60]}}}
```

A pin until the file next changes: `curl -s -X POST 'localhost:8080/override?set=superci-4cpu&pool=20&max=300'`
(`pool=-1` drops the pin).

**Move launches between regions.** `regions` is each region's weight (built-in `{"us-east-1": 2, "us-east-2": 1}`). It splits
spot launches and the hibernated pool's refills. On-demand launches (superci-4cpu and superci-8cpu) ignore it by default and
ask us-east-1 first, taking us-east-2 only for what us-east-1 could not start. `"on_demand_weights": true` in the override
makes them follow it too: each launch is split by the weights, a region that comes up short (no capacity, a quota, a refused
image) is made up for by the other in the same launch, and a stream of small launches follows the ratio (the rounding
each launch leaves is carried to the next, per set, so launches of 1 do not all go to the last region). A weight of 0 is
allowed while another region has a weight above 0: that region is kept (its machines are listed and ended) and is asked
only for the other's shortfall. So all launches to us-east-2 with us-east-1 as the fallback:

```json
{"on_demand_weights": true, "regions": {"us-east-1": 0}}
```

The override's `regions` entry names only the regions it changes (a weight it leaves out keeps the built-in one), so this is
us-east-1 0 and us-east-2 1. The weights and the switch apply within 30 s of the file changing, with no restart. Weights
reach only launches made after them: sleepers already in the hibernated pool stay where they are until they age out
(`max_age_hours`), and a sleeper resumes in its own zone. 7:3 to us-east-2 is `{"us-east-1": 3, "us-east-2": 7}`. With the
switch off, a weight of 0 leaves on-demand launches asking us-east-1 first. Watch the `fleet` log lines (`region=`, `step=...on-demand`,
`...on-demand-for-<region>` for a shortfall made up in the other region) and `us-east-2`'s on-demand vCPU quota (4,000: the Nov 28
peak was 3,832 combined).

**Roll back a config.** Release an older commit of main (Roll back, below); the instance installs it within a minute.

**Read metrics.** The dashboard `superci-pull` (us-east-1) shows the alarms, queue wait, jobs waiting and machines per
set, the registration rates, registrations and errors, spend against the daily cap, and the listener's warnings.
CloudWatch, namespace `superci-pull`: `Heartbeat`, `OrgRegistrationRate`, `OthersRegistrationRate`,
`OurRegistrationRate`, `SpareRegistrationRate`, `RegistrationWindowUse`, `OrgRateKnown`, `AdmitRate` (the admitted
rate a second), `RegistrationQueue` (machines that wait in order), `Registrations`,
`RegistrationRefusals`, `RegistrationErrors`, `LaunchShortfall`, `QueueWait` (seconds per started job, with
percentiles, and again per set under the dimension `Set`), `StalledSets` (also per set, under the dimension `Set`: 1 while that set's jobs have waited 10 minutes with none started), `Orphans`, `SpendTodayUSD`, `SpendDailyCapUSD`, `SpendMonthUSD`, `SpendPerHourUSD`,
`SpendCapped`, `Machines`, `OnDemandShare`, `OldestWaitingJobAgeS` and `OldestUnregisteredMachineAgeS` (the longest
waits in progress of any set); `BudgetDenied` (registrations the budget turned away, GitHub never asked; dimension
`Reason`: `tokens`, `throttled`, `queued`); per set (dimension `Set`): `Machines`, `IdleRunners`,
`BusyRunners`, `Pool`, `JobsWaiting`, `OldestWaitingJobAgeS`, `OldestUnregisteredMachineAgeS`; per dispatch size (dimension `Set`) `IdentitiesOnline`
and `IdentitiesBusy`, from one listing of the identities group every 5 minutes (a count older than 15 minutes is not published; they are GitHub's REST
status, not to be trusted for a broker session, and no alarm reads them), and `IdentitiesLabeled` from the same listing (the identities that carry the size's
label, whatever their status: the alarms read it, with `IdentitiesPolling`); and `IdentitiesPolling` (dimensions `Set` and `AZ`), published by each identity
host, not by the listener: the listeners holding a session with GitHub's broker. A wait is published
while it lasts: `OldestWaitingJobAgeS` is the age of the oldest job that was offered or assigned and has not started,
and a machine still told to wait writes a `jit.wait` timeline event every 30 s with the reason.

**Alarms** (`deploy/alarms.sh`). The alarms hold state for the canary gate (`tools/gate` reads each one's state) and for the dashboard, and
notify nobody: none has an alarm, OK or insufficient-data action, and nothing is subscribed. `alarms.sh` writes each alarm with no actions (a
`put-metric-alarm` replaces the alarm's whole configuration, so a rerun also clears the actions an earlier run set), drops the daily budget's
notifications, and deletes the old SNS topic `superci-pull-alarms` when it has no subscription, confirmed or pending. A topic that has one is left, with a
line naming it: removing a subscriber is the operator's to decide. To be told of an alarm again, add actions to `alarm()` and `math()` in `alarms.sh`; do not
subscribe a topic by hand, since the next run would put the alarms back without an action.

| Alarm | Fires when | Rolls a canary back |
| --- | --- | --- |
| superci-pull-listener-down | no heartbeat for 3 minutes | yes, every canary |
| superci-pull-jobs-stalled | any set's jobs have waited 10 minutes with none of its jobs started, for 2 minutes (listener-wide: a page) | no |
| superci-pull-jobs-stalled-`<size>` (2cpu to 32cpu) | that set's own `StalledSets` (dimension `Set`) at 1 for 2 minutes | yes, a canary whose job ran on the set |
| superci-pull-registration-refusals | GitHub refused a registration in a 5-minute period | no |
| superci-pull-registration-errors | a registration failed otherwise in a 5-minute period (GitHub's API, a name GitHub already held, the issued tag refused) | no |
| superci-pull-oldest-job-wait | the oldest job waiting for a runner, of any set, is over 60 s old, two minutes running (listener-wide: a page) | no |
| superci-pull-oldest-job-wait-`<size>` (2cpu to 32cpu) | the oldest job waiting for a runner of that set (`OldestWaitingJobAgeS`, dimension `Set`) is over 60 s old, two minutes running | yes, a canary whose job ran on the set |
| superci-pull-queue-wait-p90 | queue wait p90 over 60 s in two 5-minute periods running | no |
| superci-pull-orphans | orphans above 0 for 10 minutes (a probe runner left registered more than 3 minutes counts, and the lister removes it) | no |
| superci-pull-identity-starved-`<size>` (2cpu to 32cpu) | a dispatch size's running and waiting jobs (`DispatchRunning` + `JobsWaiting`) are over 70% of the lower of its `IdentitiesLabeled` (identities carrying its label, parked ones not) and its `IdentitiesPolling`, summed over the hosts' AZs (`IDENTITY_AZS`, as `identity.sh` reads it), for 10 minutes: its jobs wait at GitHub for a free identity, before the dispatcher sees them, which `oldest-job-wait` and the record's queue time cannot show | no |
| superci-pull-identity-none-`<size>` (2cpu to 32cpu) | a dispatch size has no identity that carries its label and polls (the lower of `IdentitiesLabeled` and `IdentitiesPolling` summed over the hosts' AZs, under 1) for 5 minutes, so all of them parked fires it: no job of the size can start, and the starved alarm sees no job, since none has reached the dispatcher. It reads a size only while the listener publishes its `DispatchRunning`, and a host that publishes nothing counts 0 | no |
| superci-pull-pool-at-floor | a set's pool at the hour's floor for 5 minutes while more of its jobs waited than it had idle runners | no |
| superci-pull-spend-daily | today's spend past 80% of the daily cap the listener runs with (`SpendDailyCapUSD`) | no |
| superci-pull-spend-capped | a spend cap is reached: pools empty, held jobs still get machines, a dispatch set stops at 110% | yes, every canary |
| superci-pull-launch-shortfall | EC2 started fewer machines than asked for 15 minutes running | no |
| superci-pull-org-rate-unknown | the organization's rate unmeasured for 15 minutes | no |

A canary goes back to Blacksmith on harm to superci's own jobs: an alarm marked yes, or a FAIL of gate 1's wall, queue
wait or failure rows against Blacksmith over the same window (`tools/gate`, `gate job --canary` and `canary.sh`). The
others show on the dashboard and tell no one. `superci-pull-registration-refusals` is the organization's cap, which every runner of the organization shares:
a job moved from Blacksmith takes one registration on either fleet.

**The canary runs on the listener.** Two systemd timers there run `tools/gate/canaryd.py` (installed by `deploy/canary-install.sh` at
each release and each boot): `observe` reads `SUPERCI_JOBS` every minute and gives each key it newly lists a SINCE, the variable's
`updated_at` (the time of the write that listed it: `canary.sh set`, GitHub's page or anything else); `tick`, a minute after the last
one ended, runs `ONCE=1 canary.sh SINCE UNTIL ENTRY` for each listed key that is due (at once when it has had no check, then EVERY,
900 s, after its last), so canary.sh's rules all hold. Its state is `/var/lib/superci-canary/state.json` (each key's SINCE, last
verdict, ticks with no check and rollbacks, and the last 200 results), copied after each change to
`s3://superci-pull-243891825325/canary-state/state.json`, from which a replaced listener starts. It sends `CanaryRun`,
`CanaryRollback`, `CanaryRollbackFailed` and `CanaryNoCheckTicks` (dimension `Job`) to the `superci-pull` namespace; no alarm reads
them. Each `observe` run first reads the listener's own `localhost:8080/state` (`CANARY_LISTENER_STATE`): with `spend.capped`, or any dispatch
set `stopped`, it sends every key `SUPERCI_JOBS` lists back to Blacksmith in that run (one `canary.sh unset`, one `CanaryRollback` a key), whatever
each key's check schedule, without waiting for the `superci-pull-spend-capped` alarm, which stays as a second route. A `/state` it cannot read
rolls nothing back and is kept as `cap_check.error` and counted in `CanaryCapStateUnreadable`. `canaryd.py observe --dry-run --listener-state FILE`
prints the rollback it would make and writes nothing. `--jobs-file FILE` (a JSON array of `SUPERCI_JOBS` entries, only with `--dry-run`) stands in for the
read of the variable, so a dry run before any key is routed shows the rollback of a real key list with no App token; an unreadable or malformed file exits 1.
After that, `observe` runs the fast rule: a key's check comes round about every 2.5 hours at 49 keys, so a key that breaks on superci (an image or tool
regression) would fail PRs that long. Each minute it reads the last 15 minutes of the listener's own `listener.jsonl` (`CANARY_LISTENER_LOG`, read from its end;
no GitHub read) and judges each routed key's superci legs (keymap.py's `legs`, matched by the record's workflow file and name) per runner size (`set`) and per
run, not per leg: one broken PR fails many legs of one run, and a size can break alone. A run failed when any of its legs failed (`conclusion` success or failure;
a cancelled leg is left out; a path-filtered leg that ends success in seconds is a success run). A source is a failed run's PR (its `refs/pull/<N>` ref, or the PR
a merge queue's branch names), else its run (job.record has no head SHA), so one broken PR, however often pushed, is one source; a machine is the failed leg's `inst`.
- **Trigger:** at least 3 failed runs of one size, at least 25% of that size's completed runs, from at least 3 sources, on at least 3 machines. It judges
  nothing: the key's check is due at once (`keys.K.failfast` in the state; a `failfast-trigger` note with the counts and sources), and the next tick runs
  gate.py on it before any other key. gate.py compares superci with Blacksmith on the same commits and excuses what both fleets fail (a broken main). A key
  triggered is not triggered again until that check has begun, and then only by a run that failed after it began.
- **Direct rollback, the emergency path:** at least 5 failed runs of one size, at least 80% of its runs, from at least 3 sources, on at least 3 machines. The
  rollback is the tick's own: `canary.sh rollback KEY TEXT` (the same `remove`, read-again, RESULT lines and notice) and `keep()` (the state's rollback,
  `CanaryRollback`), and a promotion due for the key is dropped. No rollback starts past 150 s into the run, so the last one ends inside the unit's 5 minutes.

The window starts no earlier than the write that listed the key. A log it cannot read (missing, a directory, rotated under the read) triggers and rolls back
nothing and is kept as `failfast_check.error` and counted in `CanaryFailfastUnreadable`; a read the 64 MB cap (`CANARY_FAILFAST_MAX_MB`) stopped inside the
window is kept as `failfast_check.reached: false`; a routed key keys.json does not resolve is skipped and counted in `failfast_check.skipped`.
`observe --dry-run [--listener-log FILE]` prints what it would trigger and roll back and writes nothing.

A third timer runs `canaryd.py ready` an hour after the last one ended: `tools/gate/ready.py`, the readiness check of a re-route
([its gates](tools/gate/README.md#readiness-of-a-re-route-readypy)), over each key's window (its SINCE to when it left `SUPERCI_JOBS`, or to
now), for `CANARY_READY_KEYS` in `superci-canary-ready.service` (empty: every key the state knows). Its verdict is the state's `ready`, a
line of `status`, and `ReadyVerdict` (1 READY, 0 NOT READY), with ready.py's cost line (report-only) beside it. Before each run it proves the capped rollback without
making one: `canaryd.py observe --dry-run --listener-state` on a copy of the live `/state` with `spend.capped` true, kept as `cap_proof` (ready.py's `capped rollback`
gate reads it). Read it with `python3 pull/tools/gate/canaryd.py status --s3` (no SSH), or on the listener with
`deploy/ssh.sh 'sudo env CANARY_STATE=/var/lib/superci-canary /opt/superci-canary/bin/python3 -B /opt/superci-canary/tools/gate/canaryd.py status'`.
A key routed before the canary first looked gets a SINCE that may be late, and its `since_by` says so: set it with
`canaryd.py since <key> <YYYY-MM-DDTHH:MM:SSZ> [<until>]` over SSH (`until`: the end of a routing that is over, the window `ready` judges it on), with the same prefix as `status` (the files it writes keep the timers' owner).
To hold promotions (a `[ramp: ready]` KEEP no longer moves a split to the whole job) while rollbacks, checks and notes go on: `deploy/ssh.sh 'echo "why" | sudo tee /var/lib/superci-canary/hold-promotions'` (its first line is the reason, shown in `status` and the tick's log); release them with `deploy/ssh.sh 'sudo rm /var/lib/superci-canary/hold-promotions'`. A promotion marked due meanwhile stays due and is written by the first tick after the file is gone, if the key's latest check is still `[ramp: ready]`.
It keeps its use of the listener's root volume bounded: gate.py's cache of GitHub answers is `/var/lib/superci-canary/gate-cache`, pruned
each tick to a day and 2 GB; and a tick with under 3 GB free runs no check and says so. `verify-release.sh` runs `canaryd.py health`,
which also starts `superci-canary-probe.service` (the tick's own user and environment): the role must answer as ci-runners, read the
`superci-pull-` alarms and run `gh`. The canary's IAM statements (`Canary*` in `deploy/listener-policy.json`; `CanaryReadyQuota`, `CanaryReadyLogGroups` and `CanaryReadyListMetrics` are what `ready.py` reads besides the tick's: the vCPU quota of its two regions, the listener's log group and `list-metrics`, each as narrow as AWS allows (`canary_iam_test.sh` says why where a `*` is left)) and the launch template's
canary boot line go in with `deploy/canary-iam.sh --also MetricsRead --dry-run`, then the same without `--dry-run` (`--also` names a statement besides `Canary*` that may differ), which changes nothing else (not the AMI).

**`superci-pull-pool-at-floor`.** The pool is not following the jobs. Read `curl -s localhost:8080/state | jq '.sets[]'`
on the listener: a set whose `pool` stays at its floor, or at 0, while jobs wait is reading no arrivals, or has no carried burst.
Look in the listener log for `load pools` and `save pools` errors (the IAM grant for `/superci-pull/pool/*`, or a
parameter the roll left unreadable), and for the set's JobAssigned and JobAvailable messages. To stop the wait at once,
pin the pool: `curl -s -X POST 'localhost:8080/override?set=<set>&pool=<n>'` (the next config change clears it).

**Release.** Off-peak (before 13:00Z or after 01:00Z), since a release restarts the listener: jobs wait about 10 s.
A listener that cannot reach its claims bucket does not start: run `deploy/up.sh` (it makes the bucket and grants
the role) before the first release that has claims. A release is one commit of andrewcai8/superci main, and the
same three commands release it and roll back to it:

```bash
pull/deploy/build.sh /tmp/release [commit]                # HEAD by default; git archive of the commit, built and tested on a tagged instance
pull/deploy/release.sh /tmp/release pull/deploy/ssh.sh    # the listener: binary, units, scripts, override config
pull/cache/deploy/release.sh /tmp/release                 # the cache: daemons, machine script, functions (runs cache/deploy/up.sh)
pull/deploy/verify-release.sh                             # read-only: what production runs is what the manifests name
```

`build.sh` writes a private release directory: the files at the S3 keys they go to, and the commit (`REVISION`).
Its tests run through `deploy/build-check.sh` under the machines' python3: the build host (Amazon Linux 2023) has 3.9
and the machines' image 3.12 (`tool python3` in `parity/blacksmith-ubuntu-2404.txt`), so the host installs the parity
file's version beside its own, and the check refuses a python3 of another major.minor before any test runs. It runs
`gofmt`, `go vet`, `go test ./...` and `agent.py`'s `test_agent.py`; the `pull` job of `.github/workflows/test.yml` runs the
same check under `actions/setup-python` with the same version.
Each release script writes its tree's `bin/RELEASE.json` (commit, build time, the sha256 of every file) with
`manifest.sh`, which refuses a commit not on andrewcai8/superci main (fetched exactly, from that remote only), a
script or config that is not the commit's, and a binary that does not carry the commit. It uploads from that
directory, `RELEASE.json` last, and ends with `verify-release.sh` for its part, failing if it fails. The listener
release checks the override with the new binary on the listener first, installs the binary only with the manifest's
sha256, and restarts the listener (a graceful stop closes its sessions, so the next opens at once). The listener logs
its commit at start (`"msg":"start","revision":…`; `superci-pull -version` prints it), and `pullcache version` the
daemon's.

What runs is only what a manifest names: a listener instance's boot refuses a `bin/superci-pull` whose sha256 is not
its `RELEASE.json`'s and starts no listener (the launch template takes this boot at `deploy/up.sh`), a machine runs
no `pullcache` whose sha256 is not its region's `RELEASE.json`'s (it runs on GitHub's cache), and `cache/deploy/up.sh`
puts on the functions only the zip whose sha256 the manifest names. A machine that boots in the seconds between a
cache release's `bin/up.sh` and its `RELEASE.json` runs on GitHub's cache. `deploy/up.sh` moves the listener's
template to this boot only once `bin/superci-pull` is the one `bin/RELEASE.json` names, so a replaced instance always
starts. Nothing refuses the other files where they are used: the listener's `deploy/*` and `config/config.json`, and a
machine's `bin/up.sh`, run as the bucket holds them, and `verify-release.sh` finds a change to one only after the fact;
`bin/issuer` is an operator's file, outside every manifest, which it only lists.

`verify-release.sh [listener|cache|all]` checks each bucket's manifest commit is on main, every file it lists is in
the bucket with its sha256, the bucket holds nothing else under the release's prefixes but an operator's files
(`bin/issuer`, `bin/hydrate/*.json`, `bin/dev-*/`), the running listener's sha256 and `-version`, and each cache
function's `CodeSha256` in both regions, and runs `deploy/templates.sh check --commit <the commit its manifest names>`,
which `release.sh` also runs before any upload (`--pre-upload`: the commit's pin, the identity templates and the listener's
group only): every launch template tagged `purpose=superci-pull` or named `superci-pull-*` names an image EC2 lists. The
commit's own pin for each region exists, is ours and is available (a release that would boot another image is refused,
naming the region, the AMI and why). An identity template's `$Default` names an image that exists, is ours and is available;
it need not be the commit's pin, so a rollback to a commit that pins another copy of the image is not refused (a `note`
line says the host is not on the pin). A dispatch set's `<deployment>-<size>` has both `$Default` and `$Latest` on the
released commit's pin (the listener launches the version it makes, and makes it the default; after a rollback they are
that older commit's pin, which is why `verify-release.sh` reads the commit from the bucket's manifest, not this checkout's
`config.json`); a hibernated pool's `<deployment>-<size>-hib-<type>` (a dispatch size of the merged config, `config.json` under
`deploy/override.json`, with `hibernated` above 0, and a type of that size) is checked as a dispatch template is, and its
`$Default` and `$Latest` also have `HibernationOptions.Configured` true and an encrypted root (the listener makes them after its
restart, so `--pre-upload` leaves them out; one whose type left the size is retired; one whose size has `hibernated` 0 but still
launches the type is a `note` ("kept for the next turn-on of the pool"), not a failure: `retire` does not delete it, and its
versions are not read); the listener's template names, at the version its group launches, an image that exists and is available
(Amazon's AL2023; its `DeprecationTime` is printed); another template of the namespace is retired, fails, and prints the
`delete-launch-template` line. `check` never deletes. A type that leaves a size leaves its hibernated template behind (the listener
makes templates and never deletes one), so `release.sh` runs `deploy/templates.sh retire --commit <the commit>` after the listener's
restart and before `verify-release.sh` (not under `TEMPLATES_SKIP`): for each retired template it reads the id and name again and
deletes it only if the name starts with `superci-pull-`, is `<deployment>-<size>-hib-<type>` of a size of that commit's config, and
`<type>` is not one that size launches (a size whose pool is turned off keeps its templates, so those are refused, not deleted). It
logs a `deleted` or `refused` line for each; `retire --dry-run` prints `would delete` and deletes nothing; a failed delete fails the step
with the by-hand line, and `verify-release.sh` then fails on the template. A commit from before the pin (no `image` in its `config.json`) has
no pin to check: its dispatch templates need only an image that exists and is available. A set's template is named
`<deployment>-<set>`, so a dev listener's start never writes into production's. For an emergency the check cannot
pass, `TEMPLATES_SKIP=<reason> pull/deploy/release.sh ...` skips the pre-upload check, prints that it did and why, and
records the reason as the release's `"templates"` in `bin/RELEASE.json` (`"passed"` otherwise), as `PARITY_SKIP` does for
`"parity"`; an empty reason is refused. The check after the restart still runs, and reports any image that is not there.

**Parity.** A job on superci runs in the environment a job on Blacksmith does: the runner user, its uid, gid, groups
and HOME, the file mode mask 022, its sudo rules (NOPASSWD), its ulimits, the commands on PATH and the key tools'
versions. `parity/blacksmith-ubuntu-2404.txt` is that
environment, as `parity/probe.sh` printed it in a job on `blacksmith-4vcpu-ubuntu-2404` and `blacksmith-8vcpu-ubuntu-2404`,
with each difference superci accepts written beside it (`allow`, and why). `release.sh` runs `deploy/parity.sh` before
it uploads anything: it checks each region's pin (below, "Moving the image pin"), boots one machine of superci-4cpu's
shape from exactly the pinned image with the commit's `boot.sh` up to the job's branch, runs the probe there as the
agent runs a job (`agent.py --probe`), and refuses the release on any difference (`parity/compare.py`), on a pin it
cannot use, or when the regions' copies are of two builds. A boot or agent change that alters the job's environment, or
an image that does, so never reaches a machine that takes a job (Nov 28: a mask of 077 that boot set made dpkg-deb
refuse a package and four unit tests fail on every superci shard that held them). The image cannot move without a
release: the listener boots the pin and nothing else. (It used to boot the pinned RunsOn build, or once RunsOn had
deleted it the oldest newer one, so a listener restart could move every machine to a build no parity check had booted.)
To re-take the manifest, run the probe as a step of a job on each Blacksmith label and keep the lines it holds.
The probe also runs docker as megpt's jobs do (`services: redis`, `container:`, `docker run` scripts, buildx builds), as the
runner user in the `docker` group with no sudo and no `--privileged`, and the manifest holds each check as a function:
`docker info` answers (`info`), it answers to the runner alone (`no-sudo`), `docker buildx version` (`buildx`), a
`docker buildx build` of a two-line Dockerfile with no push (`build`), a `docker pull redis:7-alpine` (`pull`), a
`docker network create` (`network`), a `redis:7-alpine` started on that network as megpt's `services: redis` jobs start it, with
`--health-cmd 'redis-cli ping'` and port 6379 published on every address (`-p 6379:6379`; a port something else holds is its own
check, `port`), that becomes healthy within 45 s (`service-healthy`), a `redis-cli -h redis ping` from a second container on the
network (`service-network`) and a PING from the host to `localhost:6379` (`service-published`), and the containers, the network and
the image gone afterwards with nothing of theirs running (`cleanup`). Each prints a `docker <check> ok` or `docker <check> FAIL
<why>` line, and a check that is not ok, or not printed, is reported as `docker <check>: FAILED: <why>`. Docker stays off the critical
path: it gates only the jobs that use it, never a release. By default `parity.sh` prints those lines and one summary, `docker parity: PASS` or
`docker parity: FAIL (<checks>)`, and the release goes ahead; `release.sh` prints the summary again and records it as `"docker_parity"` in
`bin/RELEASE.json` (`"skipped: <reason>"` under `PARITY_SKIP`), where routing tooling reads it. With `PARITY_DOCKER_REQUIRED=1` (set it once
jobs that use docker route to superci) a docker FAIL refuses the release as any other difference does. Every other parity check is fatal
either way. The checks are held to a
240 s budget as a whole (a step, the health wait included, is cut at what is left of it) and the cleanup after them to its own 45 s,
so a docker that stops answering ends the section in under 300 s; it takes about 10 to 20 s when docker works (the
pull and the first health check are most of it). It pulls from Docker Hub, so a rate limit fails it at `pull`. A cleanup
whose listings fail or are cut is a failed `cleanup`, not an empty one. The probe also prints
`dockerinfo` lines (version, storage-driver, cgroup-driver, cgroup-version, buildx, seconds): evidence, not yet held; the manifest
says which to compare with a Blacksmith job's once a smoke workflow has printed them there. `deploy/parity_probe_test.sh` runs the
probe against a fake docker for each way a check fails.
The commit's `boot.sh`, `hydrate-stop.sh`, image, regions and machine type are checked with this checkout's probe,
`compare.py` and manifest (and its `agent.py` when the commit's has no `--probe`), so a rollback to a commit from before
the check is checked too. A rollback to a commit from before the pin (no `image` in its `config.json`) boots what that
commit's listener would: the old rule over the `ImageConfig` in its `main.go`; the check's first lines say which part came from where, its last `parity: PASS` or
`parity: FAIL`. The machine phase is bounded at 15 minutes and the machine is terminated on any exit. For an emergency
release the check cannot pass, `PARITY_SKIP=<reason> pull/deploy/release.sh ...` boots nothing, prints the reason and
records it as the release's `"parity"` in `bin/RELEASE.json` (`"passed"` otherwise).

Before the release that moves the pool parameter to `/superci-pull/pool/<deployment>`: apply `deploy/listener-policy.json`
(`aws --profile ci-runners iam put-role-policy --role-name superci-pull --policy-name superci-pull --policy-document file://pull/deploy/listener-policy.json`)
so the new listener may read and write it, and run `deploy/alarms.sh` for the alarms. The first start after the
release finds no saved burst there and starts from 0 once. The policy still grants the old parameter
`/superci-pull/pool`, which the previous binary uses, so a roll back works; drop it with that binary.

**Moving the image pin.** `config.json`'s `image` is the AMI id each region boots: a copy in our account (243891825325) of
the RunsOn build the release's parity check passed, so RunsOn deleting its own cannot take it away. Only the built-in
`config.json` holds it (a release's binary carries it; an override file that changes it is refused), and `findImage` uses
exactly that id, with no fallback. At start the listener checks each region's pin: if EC2 does not list it, it is not
`available` or another account owns it, that region launches nothing (what it was to start is asked of the other region),
the listener logs `image refused` with why, and publishes `ImageRefused` (regions refused), which pages as
`superci-pull-image-refused` (`deploy/alarms.sh`). It never boots another build. Fix the pin and release.

The checked-in pin is our hibernation-capable copies of `runs-on-v2.2-ubuntu24-full-x64-20261120075252` with the action
archives baked in (`deploy/image.sh`, below): `ami-078adff8004f64c42` in us-east-1 and `ami-072da652556b9985d` in us-east-2,
each tagged `superci-pull-image=runs-on-v2.2-ubuntu24-full-x64-20261120075252-hib-b01a4309` and `purpose=superci-pull`. The
copies they replace stay, since a rollback to a commit that pins them needs them: the hibernation-capable copies without the
archives (`ami-0728db02a64632720` in us-east-1 and `ami-02529511f07cdc8cb` in us-east-2, tagged `...-hib-9e7cfe5c`), and the
plain copies before those (`ami-0ec23d36a2f286d1f` in us-east-1, from RunsOn's `ami-0e27793ea7687e478`, and
`ami-00529e5ed16dccb52` in us-east-2, from `ami-0b6646f1c9e4d3a18`, tagged with the bare build). A placeholder
(`ami-REPLACE-<region>`) ships nowhere: `TestNoImagePlaceholderShips` fails `build.sh`'s `go test`, and
`deploy/parity.sh` refuses the release, while one is there.

To move the pin to a RunsOn build (the build in use today is `runs-on-v2.2-ubuntu24-full-x64-20261120075252`, which is
`ami-0e27793ea7687e478` in us-east-1):

```
eval "$(aws --profile ci-runners configure export-credentials --format env)"
[ "$(aws sts get-caller-identity --query Account --output text)" = 243891825325 ] || echo "not ci-runners" >&2
BUILD=runs-on-v2.2-ubuntu24-full-x64-20261120075252   # the RunsOn build to pin
for r in us-east-1 us-east-2; do
  # 1. RunsOn's image of that build in the region, copied into our account in the same region
  SRC=$(aws ec2 describe-images --region $r --owners 135269210855 --filters "Name=name,Values=$BUILD" Name=state,Values=available \
    --query 'Images[0].ImageId' --output text)
  [ "$SRC" != None ] || { echo "RunsOn has no $BUILD in $r" >&2; break; }
  NEW=$(aws ec2 copy-image --region $r --source-region $r --source-image-id "$SRC" --name "superci-pull-$BUILD" \
    --description "superci-pull's copy of RunsOn $BUILD" --query ImageId --output text)
  aws ec2 wait image-available --region $r --image-ids "$NEW"
  # 2. tag the copy with the build it copies, which parity.sh reads to see both regions hold one build
  aws ec2 create-tags --region $r --resources "$NEW" --tags Key=superci-pull-image,Value=$BUILD Key=purpose,Value=superci-pull
  echo "$r $NEW"
done
```

3. Put the two ids it prints in `pull/config.json`'s `image` (one per region), commit, `build.sh`, and `release.sh`. The
release's parity check boots the pinned id in us-east-1, and refuses unless it passes; a release that passes pins the image
every machine boots from the listener's restart on. (If the source snapshot is encrypted with RunsOn's key, `copy-image`
needs `--encrypted --kms-key-id <our key>`; its error says so.) 4. Never deregister a pinned copy, or delete its snapshot,
while a release references it: a roll back is a release of an older commit, whose pin is the older copy, so keep a copy until
no commit you may roll back to pins it (`git log -S<ami id> -- pull/config.json` lists them).

**The hibernation-capable image.** The RunsOn build cannot hibernate as shipped (`ec2-hibinit-agent` is installed but disabled, and
logind answers the sleep key with a suspend an EC2 machine cannot do: the machine sat in `stopping` over 3 minutes). `deploy/image.sh`
builds the image that can, from the pin in `config.json`, and prints the two ids to pin; `deploy/image-setup.sh` is the whole change:
`systemctl enable hibinit-agent` and logind's `HandleSuspendKey=hibernate`. The agent asks the metadata service at each boot whether the
instance was launched with `HibernationOptions.Configured` and exits at once when it was not, so a machine launched as the fleet's are
makes no swap file, takes no disk and adds only that call (about 70 ms of CPU, off the boot's critical chain). Launched with it, the agent
makes `/swap-hibinit` (the size of RAM) and writes `resume=` into GRUB within seconds of boot; no reboot and no fstab line is needed, and
EC2 accepts the hibernate once the instance has run about two minutes (before that it answers `UnsupportedOperation ... not ready to
hibernate yet`: retry). Hibernation also needs an **encrypted** root of at least RAM plus the set's `disk_gb` (superci-8cpu's reserve on
`m8a.2xlarge`: 32 GiB + 80 GB = 112 GB, the largest root of the reserves, which `image.sh` proves: it reads each size's `hibernated_types`
in `override.routed.json`, so superci-8cpu's 64 GiB spot types, which no reserve uses, are not proved) and a launch with
`HibernationOptions.Configured=true`; the image carries neither, so a machine of the fleet's launch template is not affected.

The build id is the pin's RunsOn build plus the first 8 hex of the sha256 of the setup (`<build>-hib-<8 hex>`, over `image-setup.sh`,
`image-actions.sh` and the pins of `actions/archive.list`, below), so one pin and one setup are
one build: a second run finds the images by their `superci-pull-image` tag in each region and builds nothing, and an edit to the setup or
the list is a new build beside the old. `image.sh` never deregisters, deletes or changes an image that exists and never writes `config.json`. It makes a
builder of the pin, applies the setup, seals it (user, key and cloud-init's record of the boot removed) and makes the candidate, tagged only
`superci-pull-image-candidate`; then it launches three machines of the largest hibernating type of superci-2cpu, superci-4cpu and superci-8cpu: one with
hibernation (hibernated and resumed: the same boot id and the memory it held), one launched as the fleet's are, and one of the pin, and a fourth
with hibernation of their smallest hibernating type by RAM (superci-2cpu's m8a.large, a 48 GB root), hibernated and resumed the same way,
since hibinit-agent sizes its swap file and the kernel its image by the machine's memory. The
normal machine must have no swap, no swap file, no `resume=`, no failed unit, the pin's disk use, exactly `hibinit-agent` more enabled and a
boot no slower than the pin's (both measured on a second boot: a snapshot's first boots are cold, a fresh image's took about 2.5 s longer
whatever it held). Only then is the candidate tagged `superci-pull-image` and `purpose=superci-pull`, as the pin's copies are, and copied
to the other region. A failed proof leaves the candidate untagged (its delete line is printed, never run), copies nothing and exits 1;
every instance it made is terminated and confirmed. Put the ids it prints in `config.json`'s `image`, commit, and release: the release's
parity check boots the new pin, and the old copies stay for any rollback to a commit that pins them.

**Action archives.** A job's "Set up job" and each local composite action's start download every remote action from GitHub, and
those downloads stall: on Nov 28, 18 of 44 stalled legs were an action tarball (`dorny/paths-filter` 9, `oven-sh/setup-bun` 5,
`actions/download-artifact` 4). The runner (2.338.2) reads `ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE`, a directory laid out
`<dir>/<owner>_<repo>/<sha>.tar.gz`, before it downloads; a file that is not there falls back to the download, so a pin the image lacks
costs what it costs today and never fails a job. The image sets the variable to `/opt/actionarchivecache` in `/etc/environment` (read
on Nov 29 from a machine of `ami-0728db02a64632720`; the runner gets it through sudo's pam_env, `boot.sh` does not set it) and held 204
archives, 9 of the 32 pins megpt-mono's workflows use. The info call ("Getting action download info") still happens, so the cache
removes the tarball download only, not the info-API stalls (research, `v4/actioncache/REPORT.md`).

- **`actions/archive.list`** is the list of those pins, `owner/repo@sha` a line, generated and never written by hand:
  `python3 -I pull/tools/actionarchive/actionarchive.py gen --gh Authentic-Intelligence/megpt-mono main --out pull/actions/archive.list`
  ([tools/actionarchive](tools/actionarchive/README.md): every remote `uses:` under `.github`, through local composites at any
  path and through remote composite actions' own pins; `--git REPO REF` and `--dir ROOT` read a clone or a fixture). The generator reads
  megpt-mono through `gh` (one GraphQL call), and image.sh reads the list from the checkout the way it reads `config.json`: the build is
  a function of files in this repository, so a build is reproducible and its id covers what it baked.
- **`deploy/image-actions.sh`** runs on the builder after `image-setup.sh`, not at boot: it fetches each pin from the API's tarball URL
  (the one the runner is given; the image's own archives are those bytes: a codeload `tar.gz` has another top-level name) into
  `/opt/actionarchivecache/<owner>_<repo>/<sha>.tar.gz`, keeps an archive the image already holds, and **stops the build** on any
  archive that is missing, not gzip, not one top-level directory, or whose pax header does not name the pinned commit. 23 archives took
  12 s on a lab machine. The proof machine launched as the fleet's are is then checked for every listed archive (present, gzip), the
  runner's variable and the list in the image, and its disk use may exceed the pin's only by the archives' bytes.
- **Drift: `deploy/actions-drift.sh`** compares the list with the pins megpt-mono's `main` has now. At **`image.sh`** (before a builder
  is launched, and not when it reuses an image) it **fails** the build on a pin the list lacks, and on a repository it cannot read: an
  image takes its list for its whole life, so a build with a stale one wastes the build and keeps the miss
  (`ACTIONS_DRIFT_SKIP=<reason>` builds anyway). At **`release.sh`** and **`verify-release.sh`** it **warns** and names the pins: a
  release carries the listener and the machines' boot, and the fix is an image build, so one moved pin (one did in 30 days) must not hold
  a rollback or an unrelated release. A pin the list holds and megpt-mono no longer uses is a note: the image keeps it, it costs a
  few MiB.
- **A pin that moves.** Run the `gen` line above, commit the list, run `image.sh` (a new build id), put the ids in `config.json`,
  release. Until then the new pin downloads as before.

**Recycle.** A release that changes what a machine runs at boot (boot.sh, the image, the disk) makes a new launch
template version. Each reconcile pass the listener replaces up to 5 idle machines per set that booted from an older
version (EC2's `aws:ec2launchtemplate:version` tag): an idle runner is removed first, as a retire is, a machine with no
runner yet ends, and a busy one finishes its job. A pool of 100 turns over in about 3 minutes; the timeline marks each
`machine.retired` `why` `recycle`. A canary is judged only once no idle machine of the old version is left.

**Roll back.** Release an older commit of main: `build.sh /tmp/rollback <commit>`, then the release scripts.

A build before round 2 does not know the deployment tag, the issued tag or the runner group `superci-pull`: rolling
back to one moves nothing back to the Default group, and it would grant runners to machines this build issued. Roll
back across round 2 only after draining (`override?pool=0&max=0`, then no machine left).

**Replace the listener, with no SSH.** Mark its instance unhealthy; the Auto Scaling group replaces it with one that
boots from the launch template (`up.sh` makes its versions) and the latest binary in S3. Measured Nov 25: the new
instance answered on the Elastic IP 32 s after the call.

```bash
aws --profile ci-runners --region us-east-1 autoscaling set-instance-health --health-status Unhealthy --instance-id \
  $(aws --profile ci-runners --region us-east-1 autoscaling describe-auto-scaling-groups --auto-scaling-group-names superci-pull-listener --query 'AutoScalingGroups[0].Instances[0].InstanceId' --output text)
```

To stop taking jobs, send the jobs back to Blacksmith with the fleet switch (megpt-mono's `SUPERCI_JOBS`, which
since #34100 routes a switched job to `superci-<N>cpu`; `tools/gate/canary.sh unset` deletes it and `canary.sh set '["test-go"]'`
re-routes, both on the App's variables token, [below](#the-tools-read-github-on-the-apps-budget)); to stop launching at once,
`curl -s -X POST 'localhost:8080/override?max=0'` (machines end as their jobs finish).

**Resilience.** systemd restarts a process that crashes (5 s), and the health check (`deploy/health.sh`, every 15 s)
acts on one that hangs. A check fails when `/healthz` does not answer 200 (the reconciler has not finished a pass for 2
minutes) or when the instance does not hold the Elastic IP; GitHub's or EC2's slowness does not fail it. `/healthz`
failing for 30 s on a listener that has run for 60 s restarts it, once (`TimeoutStopSec=15`: a graceful stop, else
killed). From the hang to serving again that is about 3 minutes after a graceful stop, 4 if the process had to be
killed and GitHub holds its dead sessions; a shim notices a silent connection after 60 s and then waits 3 minutes, so a
restart inside that window resumes its job. A restart that does not cure it (still failing 30 s after the new
process has run 60 s), a second hang within 10 minutes of a restart, or any failure that lasts 300 s (the Elastic IP
lost, a listener that never settles) marks the instance unhealthy, once, and the Auto Scaling group replaces it (the
call ignores the group's 300 s grace period, which would drop it). A listener started less than 60 s ago, or in
systemd's starting or stopping state (a release's restart among them), is not judged, and an instance under 10 minutes
old is not marked. An instance that cannot take the Elastic IP at boot marks itself unhealthy at once. The group also
replaces an instance EC2 reports down. A replacement takes the Elastic IP and the TLS key, so machines keep their
address and pin, adopts every machine of the deployment from EC2 and every runner from GitHub, and decides nothing
until every region is listed and each set's session has given the queue's statistics. After a crash, GitHub refuses a
new session for a set while the dead one's lapses (30 to 75 s measured).

**Deploy from scratch.** `deploy/up.sh <admin-cidr>` (role, parameters, bucket, groups, address, launch template),
`deploy/build.sh <dir>`, `deploy/release.sh <dir> pull/deploy/ssh.sh`, `deploy/up.sh` again (it starts the group once a release exists), `deploy/alarms.sh`.
The listener makes the runner group `superci-pull` at its first start. **Tear down.** `deploy/down.sh` deletes the
scale sets and every resource tagged `purpose=superci-pull`; the empty runner group stays at GitHub.

**Load test.** `bench/workflow.py` writes the workflow (a wave of mixed sizes per push, a matrix burst for a push
whose message says "burst"); `bench/measure.py BRANCH SINCE UNTIL listener.jsonl` measures it against the pass bar;
`bench/orphans.py` lists orphaned machines and runners.

## Security

- **Who may use the runners.** The runner group `superci-pull` admits megpt-mono only (`repositories` in the config),
  never a public repository. The listener makes and keeps the group with the App's
  `organization_self_hosted_runners: write`, and acts only on its own group's sets.
- **What a job can do.** A job is root on its machine, can read its identity document and its user data (boot.sh as gzip: the template holds it zipped
  because the script as text was 16,293 of EC2's 16,384 bytes with a real pin), and can
  stop its power-off. It cannot get a second runner, from this listener or the next (the machine's claim), and its
  machine ends when its job completes. The machine's role reads the cache bucket and invokes the cache broker; it
  cannot write EC2 tags. Measured below (Round 2, live proof).
- **What the listener can do.** Its role launches only from launch templates tagged `purpose=superci-pull`, only
  instances it tags so, only the RunsOn image (owner 135269210855) or our own, and only into our security groups.
  It changes runner templates only, never the listener's own (tagged `superci-pull-role=listener`) nor the push
  plane's. It writes only the issued and notice tags after launch, and ends only instances tagged
  `purpose=superci-pull`.
- **SSH.** Port 22 of the listener's group admits the admin address up.sh was given (72.226.74.73/32). The template
  names no key pair; `deploy/ssh.sh` pushes a key made for one session with EC2 Instance Connect. The key pair
  `superci-pull` an earlier `up.sh` imported is unused, and its private half is not kept here; delete it when no
  instance launched before round 2 is left.
- **Port 8443** is open to everyone: machines of both regions reach the listener there, and it serves only a machine
  whose identity document AWS signed for one of its instances.
- **Follow-up: a GitHub App of its own.** The listener uses the push plane's App (its credentials copied to
  `/superci-pull/github-app` by `up.sh`), whose key is shared with the push plane, and holds `actions: write` only
  to re-run lost jobs. An operator should create an App for superci-pull alone, with `organization_self_hosted_runners:
  write` and `actions: write` on megpt-mono, install it on the organization, and put its id and key in
  `/superci-pull/github-app` (and its installation id in `installation`).

### The tools read GitHub on the App's budget

The gate, the timeline, the logs tool, the stall report, the readiness check and the canary (`tools/gate/gate.py`, `tools/timeline/timeline.py`, `tools/logs/logs.py`, `tools/gate/stallrep.py`, `tools/gate/ready.py`, `tools/gate/canary.sh`) read GitHub
on the App's installation budget, not on the operator's personal token, which every session on the operator's host shares
(it reached 0 on Nov 27 at 18:13Z, writes refused too, and a re-route and the canary's checks waited on it).

- **How.** The listener's admin endpoint (`POST /github/token?scope=S` on port 8080, `apptoken.go`) answers an installation
  token of one scope, held until under ten minutes remain (each scope separately), never logged, and not served on the public
  port. A token has exactly one permission, so what leaves can do that and nothing else:

  | Scope | Permission it is minted with | Repositories | Used for |
  | --- | --- | --- | --- |
  | `actions` (the default) | `actions: read` | the config's | runs, jobs, logs |
  | `variables` | `actions_variables: write` (the App's "Variables" permission) | megpt-mono | `SUPERCI_JOBS`: the canary's checks, its rollback, `canary.sh set/unset` |
  | `contents` | `contents: read` | megpt-mono | `scripts/verify/ci-limits.tsv` from main (`gate --limits FILE` makes no call) |

  The tools reach it through `deploy/ssh.sh`, so the App's key never leaves the listener and the tools never read the SSM
  parameter. `tools/timeline/apptoken.py` keeps each token in the process's memory and gives it to each `gh` call as
  `GH_TOKEN`; `canary.sh` takes it into a shell variable and sets it for each call. Nothing writes or prints it.
- **A scope the installation lacks.** The listener reads the installation's permissions with the App's JWT
  (`GET /app/installations/<id>`, held for a minute) before it mints, and answers 422 naming the permission
  (`"actions_variables: write"`, and what the installation holds) when it is missing or held at a lower level; GitHub's own 422 on the
  narrowed mint is answered the same way. It never answers a broader token in its place, and an unknown scope is a 400.
- **Refusal.** With no App token (ssh or the endpoint down, the permission not granted) `gate.py`, `timeline.py`, `logs.py` and
  `canary.sh` exit 2 and say why; they never fall back. A refusal in the middle of a command (a token refresh that fails during
  a long gate) is `apptoken.AppTokenRefused`, not a `SystemExit`, so no per-run "skip this run" catch can swallow it and judge a
  sample that lost runs; each tool's `main` ends with exit 2. A refused contents token ends `gate job` the same way, and the
  message says to pass `--limits FILE`. A message about a token never holds one (ssh failing after curl
  printed a token says only the exit code and status). `--personal-token` (`gate.py`, `timeline.py`, `logs.py`, before the
  subcommand for the first two) and `SUPERCI_PERSONAL_TOKEN=1 canary.sh` spend the shared personal budget on purpose and print
  that they do. `gate scale` reads no GitHub for a window the listener's job records cover, and refuses at its first call
  otherwise. `SUPERCI_APP_TOKEN_CMD` (a stub for the ssh call, which finds the scope in `SUPERCI_TOKEN_SCOPE`) is honoured only
  with `SUPERCI_TEST=1`, which the tests set.
- **The floor.** `canary.sh` reads `rate_limit` with the token its checks use, so its 1,500 floor is that token's own budget.
  A tick that cannot get a token is skipped and logged; the watch does not stop.
- **The rollback never waits on the endpoint.** `canary.sh` keeps the variables token at most 300 s (the listener hands out a held
  token with over 10 minutes left, so one may expire 10 minutes after the ask) and drops it when GitHub refuses a call made with it,
  asks once more and tries again. Before its loop it reads `SUPERCI_JOBS` once and refuses to start when it cannot (an old listener
  answers an actions token for `scope=variables`), so no watch runs that could not roll back. For a rollback it asks 3 times (each ask
  bounded to 30 s, none repeated when the installation lacks the permission). When the token is refused, or GitHub refuses the write
  with a fresh one, the rollback prints `ROLLBACK FAILED` with the cause (the listener would not give a token, the token expired, GitHub
  refused it) on stdout and stderr and leaves SUPERCI_JOBS as it was (the next tick tries again), unless `SUPERCI_PERSONAL_TOKEN=1`:
  then it asks the App once (10 s) and the write goes out on the personal token and prints
  `personal-token exception SUPERCI_JOBS write`. A gate that exits 2 is logged `NO CHECK (...)`. `canary.sh set '["test-go"]'` and
  `canary.sh unset` re-route by hand with the same token and fallback, and need no aws profile and no actions token.

What each call needs (GitHub's permission names; the first column is what the tools call):

| Call | Permission it needs | Held by the App? |
| --- | --- | --- |
| workflow runs, run jobs, job logs, a run's head (`gh api repos/R/actions/...`) | Actions: read | yes (`actions: write` includes it) |
| `rate_limit` | none | not applicable |
| `ci-limits.tsv` from main (`gh api repos/R/contents/...`) | Contents: read (`contents`) | yes, since Nov 27 |
| `SUPERCI_JOBS` read, set, delete (`repos/R/actions/variables/...`) | Variables: read and write (`actions_variables`) | yes, since Nov 27 |

Personal-token exceptions (the only call that uses the personal token without `--personal-token`; it prints
`personal-token exception <name>` when it runs, and the tests hold this list to the code):

| Exception | Where | When |
| --- | --- | --- |
| `SUPERCI_JOBS write` | `canary.sh` (`personal_fallback`: a rollback's, a `set`'s or an `unset`'s write of the variable) | only with `SUPERCI_PERSONAL_TOKEN=1`, and only when the variables token is refused or GitHub refuses the write with it |

To end the exception, delete its row, its key in `EXCEPTIONS` (`tools/timeline/apptoken.py`) and its call site
(`personal_fallback`), and the rollback then fails loudly whenever the variables token is not to be had.

## Cost

Spot prices on Nov 25 2026 08:00Z (median of each size's 10 cheapest pools), with its gp3 volume, a machine-hour:
2 vCPU $0.035, 4 vCPU $0.062, 8 vCPU $0.106, 16 vCPU $0.190, 32 vCPU $0.351.

These are the median of the cheapest pools, not what a size launches into. 8 vCPU carries unit-tests' 8 vCPU legs
(microvm-design-v5, Nov 27): m8azn.3xlarge spot first (`spot_first`), then m8a.2xlarge spot, then m8a.2xlarge on demand
within `on_demand_share`. Measured on the same commit and legs as Blacksmith, their tests ran at 0.75x Blacksmith's time
on m8azn.3xlarge (n=3) and 1.03x on m8a.2xlarge (n=5). At spot $0.51 and $0.175 an hour (us-east-1, Nov 27) with the read
set's 65 s to a warm machine, a leg costs $0.0234 (1.01x Blacksmith's $0.0232) on m8azn and $0.0092 (0.40x) on m8a; with
half on each, about $0.016 (0.71x) and a wall p50 at or under Blacksmith's 60 s (m8azn about 50 s, m8a about 61 s). A
leg on m8azn.3xlarge on demand would cost $0.0557 (2.40x), so it is never asked for. The pool cap of 250 holds the
warm-first pool v5 sized at 242 for the Nov 26 peak (146 legs a minute).

| | Per hour |
| --- | --- |
| The listener (c7g.large on-demand, 30 GB gp3, the Elastic IP's public address) | $0.08 |
| Idle with no jobs routed here (no floor ships: a set's pool is 0 a window plus the hold after its last routed job) | $0.00 |
| Idle pools at full rollout, modelled over a weekday (all of megpt-mono's Linux jobs here, hydrated machines) | $17.7 on average |

A busy hour costs what its jobs run for at those prices, plus about 30 s of boot and shutdown per job (a machine runs
one job), plus the pool. `SpendPerHourUSD` is the listener's live figure.

**The root volume.** gp3, 250 MiB/s and 3,000 IOPS unless a size sets `disk_mbps` and `disk_iops` (the config takes 125 to 1,000 MiB/s and 3,000 to 16,000
IOPS, the range priced and measured here, though gp3 now takes more, at most 0.25 MiB/s for each IOPS and 500 IOPS for each GiB; it refuses a size outside
that, since a launch template EC2 refuses fails the listener's start). `superci-4cpu` sets 1,000 and 4,000. The gate found
mind-snapshot shard 3 about 10 s slower than on Blacksmith, with 41 to 43 CPU-seconds in iowait against under 1, and a 1 GiB `fdatasync` write of
3.2 to 4.3 s against 0.5 to 0.6 s: the device, not the page cache. `pull/tools/disk/lab.sh` times it on lab instances (one per setting: an `m8azn.xlarge`
on the superci image with a 60 GB root, boot.sh's `vm.dirty_ratio=50` and `noauto_da_alloc`, the root grown), Nov 27:

| MiB/s : IOPS | 1 GiB `fdatasync` write, 3 runs | 4 GiB | 4 KiB random writes, 20 s |
| --- | --- | --- | --- |
| 250 : 3,000 (before) | 3.21, 4.06, 4.06 s | 16.35 s | 3,149 IOPS |
| 500 : 3,000 | 1.16, 2.01, 2.02 s | 8.16 s | 3,149 IOPS |
| 750 : 3,000 | 0.57, 1.26, 1.34 s | 5.43 s | 3,069 IOPS |
| **1,000 : 4,000** | **0.46, 0.68, 1.00 s** | **4.07 s** | 4,095 IOPS |
| 1,000 : 16,000 | 0.46, 0.67, 0.99 s | 4.06 s | 16,800 IOPS |

Each step is device-bound (4 GiB takes 4.07 s at 1,000 MiB/s, 16.35 s at 250). 1,000 MiB/s is the smallest setting that brings the 1 GiB write to
Blacksmith's 0.5 to 0.6 s on its first run and within about 1 s on the later ones, and 4,000 IOPS is the least gp3 allows with it. 16,000 IOPS
does nothing for these writes (the random-write row is the IOPS limit) and costs 0.082 USD an hour more; it is not set. Throughput over 125 MiB/s
is 0.04 USD a MiB/s-month and IOPS over 3,000 are 0.005 USD an IOPS-month, so 1,000 and 4,000 cost 0.0548 USD an hour beyond storage against 0.0068
for the defaults: **+0.048 USD per machine-hour** (+0.0016 for a machine that lives 2 minutes), +32% on an `m8azn.xlarge` spot machine (about 0.15) and
+12% on one on demand (0.41). The listener's spend estimate uses the size's volume. The 5.4 GB that shard 3 writes is 21 s of device time at 250
MiB/s and 5.4 s at 1,000: that the shard gets its 10 s back is a prediction until the gate measures it. `m8azn.xlarge` bursts to 1,875 MiB/s of EBS
for 30 minutes a day (312 MiB/s baseline), and a single-use machine always has its burst; `m8a.xlarge` and `r8a.xlarge` burst to 1,250 (156
baseline) and were not measured. A changed template makes new machines: the listener retires the idle 4 vCPU machines of the old template version (5 a pass), busy ones finish their job, and the other sizes keep their version.

## Known limits

- **GitHub's registration cap is the fleet's real limit.** Every job is a JIT registration, and the rest of the
  organization used 2 to 4.9 of GitHub's 5 a second through the morning. Moving jobs from Blacksmith moves their
  registrations, so ramp the fleet switch gradually and watch `OthersRegistrationRate`; adding load (a test) needs
  a pool registered ahead.
- **A burst waits on registrations past the pool.** A burst of N jobs on a size whose pool holds P idle runners
  starts P at once; the rest wait for machines (about 15 s from launch to a registered runner) and for
  registrations at the admitted rate S (`AdmitRate`, the ceiling of 2 a second until GitHub refuses one). The last job of the
  burst waits about `15 s + (N - P) / S`: at S = 2/s, a 200-job burst onto a pool of 10 waits up to about 110 s.
- **gp3 storage.** 40-150 GB disks use 50 TiB per region at about 800 machines; the quota is now 200 TiB in us-east-1
  and 100 TiB in us-east-2 (`LaunchShortfall` and its alarm show the next limit hit).
- **Spot vCPU quotas** are 15,000 (us-east-1) and 5,000 (us-east-2); the region weights (2:1) follow them.
- **Re-runs after a restart** reach only jobs a spot notice found running (the notice tag), within about an hour of
  the reclaim; a job whose machine was reclaimed with no notice, while the listener was down, stays failed.
- **A machine issued a runner whose answer was lost** (the connection dropped after the tag was written) ends
  unused: one machine and one registration, never a second runner.
- **EC2's tag reads are eventually consistent.** No grant trusts them: the claim decides. A machine issued by a
  previous process whose tag a listing does not show yet is granted, its grant finds the claim taken and answers 410,
  and its end waits for GitHub's word on its runner.
- **A dispatcher that crashes in a hand-off fails that job once, and never runs it twice.** The shim drops the job's
  bytes once PAIRED comes, so from then until the machine has them the job message is only in the dispatcher's memory.
  A crash between PAIRED and the job's claim (one S3 round trip) leaves no job claim: the next dispatcher strands the
  job when either side rejoins, both are answered 410, the shim fails the job, and it is re-run once its run has
  completed. A job is stranded only by a resume, or by the process that paired it: one whose sides both gave up before
  any dispatcher answered (a listener down past 3 minutes), or whose pairing process ended with S3 still unanswered,
  stays failed. A crash after the job's claim and before its bytes reach
  the machine leaves a machine with its JOB and no job message: its agent sends EXIT 1 when no complete first message
  comes within 60 s of JOB, the next dispatcher relays it through the job it adopts, and the job fails. In both cases
  the job's claim names at most one pair, so no other machine gets the job.
- **The statistics are a lease.** When the message session has not answered for 100 s (twice its long poll),
  nothing is launched, no idle runner is retired as surplus and no machine is told to end as surplus.

## Measured (Nov 25 2026, megpt-mono)

| Test | Run | Result |
| --- | --- | --- |
| Smoke, one job per size | 45568198731 | 5/5 succeeded; jobs on a pool runner (2, 4, 8 vCPU) waited 1 s, the 16 and 32 vCPU jobs (no pool) 16 and 17 s, from launch to a registered runner in 11-15 s; each ran on its size (c8a.large, c5a.xlarge, c5a.2xlarge, c7i-flex.4xlarge, c6a.8xlarge; `nproc` 2, 4, 8, 16, 32) |
| Split, 40 jobs on `superci-4cpu` run as two sets | 45568606692 | GitHub gave 20 to `superci-4cpu` and 20 to `superci-4cpu-2`; 40/40 succeeded |
| Crash mid-run, 30 jobs over every size | 45569779369 | `kill -9` of the process at 07:39:39, then the listener's instance terminated at 07:40:40: 30/30 succeeded; at +10 min, 0 orphaned machines, 0 orphaned runners, and `Orphans` 0 in every period |
| Listener down (stopped 08:24:59 to 08:28:47) | | `superci-pull-listener-down` went to ALARM at 08:28:40 and back to OK at 08:30:40 (on `FILL(Heartbeat, 0)`; a plain heartbeat alarm stayed OK through an earlier 5-minute outage) |
| Spot reclaim mid-job (AWS FIS `send-spot-instance-interruptions`, role `superci-pull-fis`) | 45573133090 | the notice reached the listener 25 s after it was sent; AWS took the machine 2 min later and GitHub failed the job (attempt 1); the listener re-ran it 5 s after the run completed, and attempt 2 succeeded on another machine |

### Round 2, live proof: a job that keeps its machine and keeps asking (Nov 25 2026, 12:18-12:28Z)

Four runs of one job on `superci-2cpu` (branch `ci/superci-load-pull-11`, deleted after). The job replaced its
machine's `poweroff` with `/bin/true` (so neither the boot script nor its life timer could end the machine), then
started a systemd unit outside the runner's process tree that POSTed the machine's identity document to `/jit` every
3 s, logging each answer, and kept doing so after the job ended.

| Run | What happened to the listener | Asks answered | Registrations of the machine | How the machine ended |
| --- | --- | --- | --- | --- |
| 45612544464 | none (this first version killed the boot script, which ended the runner with it: exit 143) | none made | 1 | the listener terminated it 6 s after its job failed |
| 45612774653 | none | 27, every one 410 with 0 bytes | 1 | the listener terminated it 5 s after its job completed (`Client.UserInitiatedShutdown`); an ask before JobStarted arrived was read as a second ask with an idle runner, GitHub refused the runner's removal (job still running) and the runner was kept busy |
| 45613138188 | stopped 12:23:02-12:24:21; the job completed at 12:23:51 with no listener up | 12 (3 after the restart), all 410 | 1 | the new process read GitHub's redelivered completion and terminated it 20 s after its start |
| 45613663785 | killed (`kill -9`) 140 ms after it read the job's completion, before it could end the machine | 43 (17 after the restart, through 40 s of session conflicts while the dead sessions lapsed), all 410 | 1 | the new process found no runner of the machine's name at GitHub (`stuck ... runner gone`) and terminated it 58 s after its start |

### Load test: 5 jobs a second for 10 minutes, mixed sizes, and a 200-job matrix burst

`bench/replay.sh` pushed one run every 10 s to `ci/superci-load-pull-<n>` (60 waves of 50 jobs: 12 at 2 vCPU, 27
at 4, 9 at 8, 1 at 16, 1 at 32; each job sleeps 30-90 s), and after wave 30 one run of a 200-leg matrix on
`superci-4cpu` (split in two sets). Every job adds a registration the organization would not otherwise make, so the
pool was registered ahead, into the spare rate only, as the pool rule does before a busy hour (floors 670, 1,690,
500, 30 and 30, and `pool_share` 0.9). For run 1 that took 07:53-10:00Z, mostly at 0.2-0.5 a second while the rest
of the organization ran at 3.5-4.9 a second (4.94 at 08:33, past GitHub's cap on its own), and stopped for 10
minutes at 50 TiB of gp3 per region (raised to 200 and 100 TiB); for run 2 it took 10:25-10:36Z, with the rest of
the organization at about 2 a second.

| | Run 2 (45596611275..45598160040, 10:36-10:48Z) | Run 1 (45590743411..45592336094, 10:00-10:15Z) |
| --- | --- | --- |
| Jobs | 3,200 / 3,200 succeeded | 3,198 / 3,200 (2 failed) |
| Queue wait p50 / p90 / p99 / max | 2 / 3 / 6 / 22 s | 2 / 3 / 6 / 308 s |
| The 200-job burst, p50 / p90 / max | 4 / 6 / 7 s | 4 / 6 / 308 s |
| Registrations during the test | 1,125 made, 0 refused | 1,113 made, 0 refused |
| On-demand | 0 of 2,352 machines (all spot; 8 zones, 54 types) | 0 of 2,142 |
| Spot notices (real reclaims) | 124; 12 jobs on noticed machines, all finished before AWS took them | 142 |
| Organization's registration rate before / during | 3.60 / 3.76 a second (others 2.10 / 2.12, ours 1.47 / 1.63; peak 4.61) | 3.49 / 3.94 (others 2.86 / 2.53, ours 0.62 / 1.42; peak 4.53) |

Run 1 found a bug: a listing paged while runners come and go misses some, an idle pool runner never asks, and the
listener ended 969 machines whose runner one listing missed, two as their runner took a job (both jobs failed) and
others just after GitHub handed them one (15 jobs waited 303 s for GitHub to hand them on). Run 2 is after the fix
(a missed runner is checked with GitHub before its machine ends).

Returning to the built-in config after run 2 (pools to their floors, the split back to one set) left 1,300 idle
runners to remove. The reconciler removed them one at a time, a pass took over a minute, the health check failed
five times, and the Auto Scaling group replaced the instance (11:05:47, back in about 90 s). Removals and checks now
run 16 at a time.

Crash details. systemd restarted the process in 5 s. GitHub refused its sessions as conflicts while the dead
process's lapsed: 30 to 47 s per set. In that time the guard held every machine at Wait; no machine was told to end
and nothing launched (before the guard existed, the same crash ended 12 waiting machines). The Auto Scaling group
noticed the terminated instance in 55 s and started a replacement, which took the Elastic IP and answered machines
86 s after the termination, with all six sessions open at once (the dead ones had lapsed) and every machine adopted.
A graceful restart opens every session 9 s after the stop, with no conflict.

GitHub's registration cap binds the organization. The runner-id advance showed 2.9 to 5.3 registrations a second
across the organization from 06:54 to 08:00Z (Blacksmith, the push plane and us), so at the 20% margin the spare
rate was 0 to 1.1 a second. In 07:18-07:24Z megpt-mono started 1.93 jobs a second on runners (all Blacksmith) while
runner ids advanced 3.83 a second, so about half of the organization's registrations are not megpt-mono's jobs
(other repositories, or Blacksmith registering more runners than it runs jobs); which, I did not determine.
