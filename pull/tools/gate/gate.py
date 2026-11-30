#!/usr/bin/env python3
"""gate: decides whether a CI job may move from Blacksmith to superci, and whether the plane can carry the load.

  gate job verify-tools --since 2026-11-25T17:03:43Z --branch-glob 'ci/superci-load-pull-*' [--workflow lint-test-backend.yml]
  gate scale --from 2026-11-25T18:00:00Z --to 2026-11-25T19:00:00Z --trace trace.json
  gate replay-trace --hour 2026-11-25T14:00:00Z [--out trace.json]

`gate job` is gate 1 (speed parity, one job), `gate scale` is gate 2 (the whole plane over a replay window) and
`replay-trace` writes a real busy hour's arrivals for pull/bench/replay.sh to drive. The criteria and their thresholds are
the table in move-gate.md; each is a Row, and the tool prints one row per criterion and exits 0 only when every row passes.

Inputs are the GitHub REST API (cached), pull/tools/timeline for the listener's events and the unexplained time, and, read
only, CloudWatch, EC2-adjacent S3 listings and alarms of the ci-runners account (always `--profile`, never the environment).
"""
import argparse
import collections
import concurrent.futures
import contextlib
import dataclasses
import fcntl
import fnmatch
import hashlib
import json
import math
import os
import random
import statistics
import re
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "timeline"))
import timeline as T  # noqa: E402

REPO = "Authentic-Intelligence/megpt-mono"
LIMITS_PATH = "scripts/verify/ci-limits.tsv"
CLAIMS_BUCKET = "superci-pull-claims-243891825325"
CW_REGION = "us-east-1"
NAMESPACE = "superci-pull"
PASS, FAIL, NOISE = "PASS", "FAIL", "NOISE"

# Gate 1 (move-gate.md).
MIN_RUNS = 5
QUEUE_P90_SLACK_S = 3.0
# The failures row counts runs, not legs (one broken PR fails many legs of one run together), and rolls back when the failed runs exceed what
# Blacksmith's own per-run failure rate would produce by chance in n runs, with FALSE_ROLLBACK_RATE the chance that a healthy superci rolls
# back anyway: the smallest k with P(X > k) <= FALSE_ROLLBACK_RATE for X ~ Binomial(superci runs, Blacksmith's run failure rate).
FALSE_ROLLBACK_RATE = 0.01
# One failed run never rolls a canary back alone, whatever the bound: Blacksmith's rate is an estimate from a finite window, and a rate of 0.0%
# from 40 clean runs is not a proof that a run cannot fail by chance (a rate of 0 with an exact bound of 0 would roll back on the first red).
MIN_ALLOWED_FAILED_RUNS = 1
MAX_UNEXPLAINED_S = 2.0
BASELINE_HOURS = 24
# Gate 2.
ORG_CAP = 1500
ORG_WINDOW_S = 300
REGISTRATION_SHARE = 0.8
QUEUE_P50_S = 6.0
QUEUE_P90_S = 10.0
ON_DEMAND_SHARE = 0.10
ORPHAN_WAIT_S = 600
SIZES = (2, 4, 8, 16, 32)
# A canary rolls back on harm to superci's own jobs, judged against Blacksmith over the same window, never on a cause every
# runner of the organization shares. GitHub's registration cap is the organization's: a job moved from Blacksmith takes one
# registration on either fleet, so a refusal (superci-pull-registration-refusals) pages and is counted, and moves nothing.
ROLLBACK_ROWS = ("wall p50", "wall p90", "queue + wall (per shard)", "queue + wall tail (per shard)", "wall p90 (ceiling)", "queue wait p50", "queue wait p90", "failures (superci)")
# A split judges speed end to end (E2E_ROW and E2E_TAIL_ROW: what a developer waits for), so its two queue rows and its two per-shard wall rows (SHARD_ROW, TAIL_ROW) are
# report-only there: printed, never a reason to roll back. SHARD_ROW and TAIL_ROW exist in a split alone and are in no ROLLBACK_ROWS; QUEUE_ROWS are in it for a job that is
# not split and are skipped for a split (canary_verdict knows a split by its E2E_ROW). The ceiling row and the failures row are unchanged. See E2E_ROW.
QUEUE_ROWS = ("queue wait p50", "queue wait p90")
# listener-down and spend-capped stop every set, so they send back every job listed. A wait or a stall is one set's: a canary
# reads the alarms of the sets its job ran on (SET_ROLLBACK_ALARMS, one `superci-pull-<alarm>-<size>` each) and no other set's, so a
# size with a cold machine, or one that is new, cannot send back a job that ran elsewhere. The listener-wide oldest-job-wait and
# jobs-stalled still page and roll nothing back.
ROLLBACK_ALARMS = ("superci-pull-listener-down", "superci-pull-spend-capped")
SET_ROLLBACK_ALARMS = ("superci-pull-oldest-job-wait", "superci-pull-jobs-stalled")
CANARY_P90_RUNS = 20  # a p90 of fewer runs is one job: one outlier must not send a job back
ROLLBACK, KEEP = 3, 0
# A split key of megpt-mono's SUPERCI_JOBS ("<job>@50") sends a run to superci by the last digit of its run id (@10: 0; @50: 0-4; @90: 0-8), every leg
# and rerun of the run alike. `gate job --split N` reads one window of the job's runs and holds the superci half against the Blacksmith half of it:
# both ran in the same hours on the same mix of PRs, so no earlier baseline is read. Two rows are about the split itself, and are report-only (never in
# ROLLBACK_ROWS): a run with legs on both fleets and a superci share far from N% are routing faults of megpt-mono, not harm to superci's jobs, and no rollback
# of the job would mend them; the canary line carries them when they fail.
SPLIT_PERCENTS = (10, 50, 90)
ROUTING_ROW, RATIO_ROW = "routing faults (runs on both fleets)", "split ratio (superci share of runs)"
SPLIT_ROWS = (ROUTING_ROW, RATIO_ROW)
# A split's wall is judged per shard, not pooled. Pooled percentiles of two halves move with each half's mix of legs (a 4cpu leg takes about 100 s, an 8cpu
# leg about 55 s, and two halves finish different shares of each), so equal fleets read as unequal (Nov 28 09:24Z: unit-tests@50 rolled back on a pooled p50
# 0.4 s over, while per shard superci was at 1.000x on 4cpu and 0.905x on 8cpu). A shard is one leg name with its fleet label left out; for each shard on
# both halves the ratio is superci's median wall over Blacksmith's. The row's statistic is the mean of the logs of those ratios, and it FAILs when that mean
# is beyond chance above log(1 + WALL_MARGIN): a one-sided run-permutation test (permutation_p) at FALSE_ROLLBACK_RATE. WALL_MARGIN is the slowdown that is
# not worth a rollback. The test permutes whole runs, not shards, because the legs of a run share the run's weight (a big PR is slow in every shard): a
# signed-rank test over shards read them as independent samples, and on equal fleets with 10% of runs 1.3x slower the tail row false-rolled back 2.7% of the
# time at 10 runs a half (4.0% with the median row), about 1% at 24. MIN_PAIRED_SHARDS is the fewest shards a verdict may rest on, so that no verdict hangs on
# one or two shards (the signed-rank test it was set for could not reach p <= 0.01 from fewer than 7 pairs). Fewer shards paired is NOISE ("not enough shards
# paired yet"), never a verdict.
WALL_MARGIN = 0.05
MIN_PAIRED_SHARDS = 8
SHARD_ROW, CEILING_ROW = "wall (per shard)", "wall p90 (ceiling)"
# A split's speed is what a job waits for, queue and wall together: E2E_ROW judges the per-shard median of (queue + wall), superci's over Blacksmith's, against 1 + E2E_MARGIN,
# with SHARD_ROW's statistics (run-permutation test per machine size, the per-size run floor, Bonferroni over the sizes judged), and E2E_TAIL_ROW the per-shard p90 of it against
# 1 + E2E_MARGIN, as TAIL_ROW judges a wall's. They are the split's rollback rows for speed: the pooled queue rows and the per-shard wall rows (a wall is inside queue + wall,
# so a slower machine passes while the whole stays within the margin) are report-only. superci runs near-zero warm pools with a hibernated reserve that resumes in about 13 s,
# so its queue alone reads worse than Blacksmith's (p90 6 s) while queue + wall stays within about 8% of it (superci's 8cpu wall is 0.91x Blacksmith's). The per-set wait and stall
# alarms still guard a starved queue and the ceiling row a job's timeout. E2E_MARGIN is 10%: the slowdown in the time a job takes that is not worth a rollback.
E2E_ROW, E2E_TAIL_ROW = "queue + wall (per shard)", "queue + wall tail (per shard)"
E2E_MARGIN = 0.10
# A plain key (no split: its Blacksmith side is the 24 h before the window) takes the same 10% on its two p50 rows, `wall p50` and `queue wait p50` (plain_median_row): the pooled p50 at
# most Blacksmith's x 1 + E2E_MARGIN, and a median over that is a FAIL only when margin_p, a one-sided run-permutation test (a rank sum) of the runs' medians at FALSE_ROLLBACK_RATE against the margin,
# says it is beyond chance (NOISE short of MIN_RUNS runs a half). Nov 29 14:28:05Z unit-tests, the largest 8cpu key, rolled back on `wall p50: 61.0 s vs <= B p50 60.0 s`: 1.7% slower.
# `wall p90` takes the same 10% (TAIL_MARGIN; plain_tail_row): the pooled p90 at most Blacksmith's x 1 + TAIL_MARGIN, and a p90 over it is a FAIL only when tail_margin_p, a one-sided test of the mean of the slowest TAIL_SHARE of the pooled legs with
# whole runs exchanged between the halves, says it is beyond chance at FALSE_ROLLBACK_RATE (NOISE short of CANARY_P90_RUNS runs a half). Its ceiling stays strict: a p90 over the job's ceiling
# (megpt's own time limit for a required check) FAILs whatever chance says, as `wall p90 (ceiling)` does in a split. `failures (superci)` is unchanged. The split's per-shard, per-size test reads shards paired inside one window, which a plain key's two
# samples (today's superci, yesterday's Blacksmith) are not, and the pooled p50 is what the row always was; so the test is the split's (whole runs exchanged, a seeded draw, DrawnP) on run medians, ranked (margin_p).
# A split is ready to go from its share to the whole job (the ramp rule) when each machine size on superci's half has been judged, by E2E_ROW and by E2E_TAIL_ROW,
# over MIN_PAIRED_SHARDS shards and MIN_SHARD_RUNS runs a half that carry legs of that size, and neither row FAILs it (the report-only wall rows do not gate it). RAMP_ROW says so, and is report-only (in no ROLLBACK_ROWS): the
# canary line carries it as `[ramp: ready]` or `[ramp: not ready: ...]`.
RAMP_ROW = "ramp readiness"
# Every shard's median is over the legs of the runs of its half, and the legs of one run share the run's weight (a big PR is slow in every shard), so the shard
# ratios are not independent samples: the fewer runs a half has, the more of them move together, and the test's false-rollback rate drifts above
# FALSE_ROLLBACK_RATE (the run-permutation test keeps them together; MIN_SHARD_RUNS is what its permutations need to have a spread to draw from). The Nov 28
# 09:24Z window measured a run-to-run spread of 2% (Blacksmith) to 6% (superci) and a leg-to-leg spread of 7% to 11%; at those, 10 runs a half keeps the
# rate under 2%, and a real +20% is caught by then. Each half has MIN_SHARD_RUNS runs before the row can FAIL, and it is the runs with legs of the size, per size:
# megpt-mono's unit plan gives 4cpu legs to merge-queue copies and non-PR runs alone (a PR run has 28 legs, all 8cpu), so a window of 12 runs a half with 4 queue
# copies a half has 8 runs of 4cpu, C(8, 4) = 70 assignments, a least p of 1/70 over the 0.005 the size fails at: a row that can only PASS, and must not count
# as judged (a size short of runs is not judged, and the ramp rule counts it not ready).
MIN_SHARD_RUNS = 10
# The failures row is also judged per machine size, and a size is ready to ramp only with MIN_RUNS_PER_SIZE superci runs that carry its legs, failed or not
# (a size_failures row; the wall rows count only runs with a wall). The pooled row hides a size's break in the other sizes' runs: unit-tests' 4cpu legs run on main
# pushes alone, so on Nov 29 a window with 2 failed runs of 48 passed against Blacksmith's 8.6%, and the plain key's first 3 main runs on superci-4cpu went red. It is
# MIN_SHARD_RUNS, the floor the wall rows already hold each size to: with fewer, a clean size says little (a 25% failure rate shows no failure in 10 runs one time
# in 18, in 3 runs 42%); more would never be met by a size that only main pushes run (an estimate: main pushes a day times the 50% split).
MIN_RUNS_PER_SIZE = MIN_SHARD_RUNS
MAX_SHARD_LINES = 10
# A job with fewer shards than MIN_PAIRED_SHARDS (mind-snapshot has 4, verify-tools 3, test-go 1) could never be judged under that floor, so a job's floor is its own
# shard count when it has fewer (shard_floor: every shard either half ran in the window, all of them paired). Fewer shards must not make a weaker test, so a size of
# such a job is judged only once each half has the runs the run-permutation test needs to catch a true POWER_SLOWDOWN with probability POWER at the row's alpha
# (power_need). The derivation: the row's statistic t is the mean over the size's shards of log(superci's percentile / (1 + margin) / Blacksmith's). With n_s and n_b
# runs a half, t's spread under the null is s sqrt(1/n_s + 1/n_b), where s is the spread one run adds to it: a run's own weight is shared by its shards and leg noise
# averages over them, so the fewer the shards, the larger s. The test rejects when t is over z(1 - alpha) of that spread, and a true slowdown D moves t by
# d = log((1 + D) / (1 + margin)), so it is caught with probability Phi(d / (s sqrt(1/n_s + 1/n_b)) - z(1 - alpha)). With n runs a half that is at least POWER when
#   n >= 2 (z(1 - alpha) + z(POWER))^2 s^2 / d^2,
# the textbook size of a one-sided two-sample test, and the runs power_need asks of each half (never under MIN_SHARD_RUNS). s is measured on the window itself
# (null_spread): each leg over its shard's median on its own half, so a real slowdown between the halves does not read as spread, then the spread of t over
# POWER_DRAWS reassignments of those runs (the run-permutation null, which carries the percentile's own efficiency and the run weight the shards share), over
# sqrt(1/n_s + 1/n_b). That s is itself an estimate from the window's runs, and a window judged on a spread that read low by chance would have less than POWER,
# so power_need takes its upper POWER_CONFIDENCE bound (spread_bound: chi-square on the runs less the two halves' centres), and a size is judged only when the
# window can be trusted to have the power. The alpha power_need is given is FALSE_ROLLBACK_RATE over every size of the row with its shards and MIN_SHARD_RUNS a half, never above the
# alpha the test then FAILs at. The test itself is unchanged, so its false-rollback rate is FALSE_ROLLBACK_RATE as before; a size waits for more runs, never for a
# weaker test. A job with MIN_PAIRED_SHARDS shards or more keeps the rule above unchanged (8 shards, MIN_SHARD_RUNS runs).
POWER, POWER_SLOWDOWN = 0.95, 0.15
POWER_DRAWS = 400
POWER_CONFIDENCE = 0.95
# A split's tail is judged per shard too, because a per-shard median does not see one: 15% of superci's legs on cold machines at 1.5x leave every shard's median
# where it was, and the non-split rows had `wall p90 <= min(B p90 x 1 + TAIL_MARGIN, ceiling)` for exactly that. For each shard with MIN_TAIL_LEGS legs on both halves
# the ratio is superci's p90 wall over Blacksmith's, and TAIL_ROW FAILs, size by size and at SHARD_ROW's alpha, when the mean of the logs of those ratios is
# beyond chance above log(1 + TAIL_MARGIN): the same run-permutation test, over the same MIN_PAIRED_SHARDS and MIN_SHARD_RUNS as SHARD_ROW.
# MIN_TAIL_LEGS is 10: a p90 of fewer legs is its one or two largest, and one cold machine would be a tail. TAIL_MARGIN is the 10% the pooled wall p90 had, not WALL_MARGIN's 5%,
# because a shard's p90 of 10 to 20 legs is the mean of its two largest and moves more than its median does: on equal halves at the 09:24Z window's spreads
# (run 6%, leg 11%) a margin of 0.05 rolled back 1.7% of 300 seeds at 10 runs a half, and 0.10 none of 1800 (10, 12 and 24 runs, clean and noisy).
TAIL_ROW = "wall tail (per shard)"
TAIL_MARGIN = 0.10
MIN_TAIL_LEGS = 10
TAIL_SHARE = 0.20  # a plain key's wall p90 is tested on the mean of its slowest 20% of legs (tail_margin_p): twice the 10% above its p90
# The run-permutation test draws PERMUTATIONS assignments of the window's runs to the two halves: its least p-value is 1 / (1 + PERMUTATIONS), a fifth of
# the alpha (FALSE_ROLLBACK_RATE / sizes judged) of a window with three sizes in it, and a verdict is the same as at any larger number of draws within the
# draws' own sampling error, which the seed makes the same on every read of a window.
PERMUTATIONS = 2000


# ---------------------------------------------------------------------------------------------------------------------
# The domain: an observation of a job, a criterion's row, and the spread that is the noise floor.
# ---------------------------------------------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Obs:
    """One finished run of a job: how long it waited and ran, on which commit, branch and fleet."""
    job_id: int
    run_id: int
    sha: str
    branch: str
    fleet: str
    ok: bool
    queue: "float | None"  # created to started; None for a rerun attempt, whose created_at is its first attempt's. A job cancelled
    #                        before it started has created to completed: at least its queue wait, a lower bound
    wall: "float | None"   # started to completed; None for a job cancelled before it started. For a cancelled job, a lower bound
    timed_out: bool = False
    attempt: int = 1
    cancelled: bool = False
    name: str = ""  # the job's name, with its matrix leg: what a split pairs a superci leg with a Blacksmith leg by (shard_key)
    size: str = ""  # the machine size of the job's runner label (`4cpu` for superci-4cpu and blacksmith-4vcpu-*), for a name that carries none (leg_size)


@dataclasses.dataclass(frozen=True)
class Row:
    name: str
    value: str
    threshold: str
    status: str
    note: str = ""
    detail: tuple = ()  # lines printed under the row, for what a one-line note cannot hold (excluded test names)
    sizes: tuple = dataclasses.field(default=(), repr=False, compare=False)  # a split wall row's SizeResult of each machine size it judged or left unjudged; ramp_row reads them


def run_spread(obs, get):
    """The run-to-run noise of a metric: the IQR, across runs, of each run's median over its legs. A matrix job's legs differ
    systematically (leg 1 is not leg 3), and that is not noise; a one-leg job's run is its own median."""
    by = collections.defaultdict(list)
    for o in obs:
        by[o.run_id].append(get(o))
    return iqr([T.q(v, 50) for v in by.values()])


def iqr(values):
    return (T.q(values, 75) - T.q(values, 25)) if values else 0.0


def spread(values):
    """The sample's quantiles, interpolated, so the run-to-run noise is on the page next to every verdict."""
    names = (("min", 0), ("p25", 25), ("p50", 50), ("p75", 75), ("p90", 90), ("max", 100))
    return {"n": len(values), **{k: T.q(values, p) for k, p in names}}


def fmt_s(x):
    return "-" if x is None else f"{x:.1f} s"


def at_most(name, value, bound, threshold, spread_s=0.0, unit=fmt_s):
    """value <= bound passes; a pass whose margin is narrower than the sample's spread is NOISE: add runs, don't round."""
    if value is None or bound is None:
        return Row(name, unit(value), threshold, FAIL, "no data")
    if value > bound:
        return Row(name, unit(value), threshold, FAIL, f"over by {unit(value - bound)}")
    margin = bound - value
    if margin < spread_s:
        return Row(name, unit(value), threshold, NOISE, f"margin {unit(margin)} is inside the superci run-to-run spread (IQR of run medians {unit(spread_s)}): add runs")
    return Row(name, unit(value), threshold, PASS, f"margin {unit(margin)}")


OUTCOMES = ("success", "failure", "timed_out")


def is_obs(job, run, record_wall=False):
    """An Obs from a REST job and its run, or None when the job has nothing to count: it never finished, or GitHub skipped it.
    Every attempt of a run is an observation, so a failure a rerun then passed still counts. A rerun attempt keeps its first
    attempt's created_at, so its queue wait is not real and is None; its failure and its wall time (started_at to completed_at)
    are real. A timed_out job is a failure.

    A cancelled job has no outcome, but it did spend time, and a plane that is slow and gets cancelled must not look fast. It is
    an observation of at least what it spent: a job that started contributes wall = started to completed (its queue wait is real);
    one cancelled in the queue contributes queue = created to completed and no wall. A job was cancelled in the queue when no
    runner took it (no runner_name): GitHub sets its started_at to its created_at, so started_at cannot tell. Both fleets get this rule, whatever
    cancelled the job (a newer push superseding the run is not distinguishable from any other cancel in the jobs listing, and
    the same rule on both fleets keeps the p50 and p90 comparison fair). A lower bound can only under-report, so a row that fails
    on lower bounds fails on the real times too; a cancelled job is never a failure and never counts as a run.

    A split's superci job read from GitHub that no record in the window matched (with_record_walls marks it `no_record`) and that GitHub cancelled was cancelled
    in the queue too: GitHub gives a dispatched job a runner_name and started_at when its identity accepts it, before any machine has it, and the listener records a
    wall once a machine began the job. synth_job reads the same job from the records this way."""
    attempt = job.get("run_attempt") or 1
    cancelled = job.get("conclusion") == "cancelled"
    if not job.get("completed_at") or (job.get("conclusion") not in OUTCOMES and not cancelled) or (not job.get("started_at") and not cancelled):
        return None
    created, completed = T.ts(job["created_at"]), T.ts(job["completed_at"])
    queued_cancel = cancelled and (not job.get("runner_name") or (record_wall and job.get("no_record")))
    started = T.ts(job["started_at"]) if job.get("started_at") and not queued_cancel else None
    if started is None:
        queue, wall = (max(0.0, completed - created) if attempt == 1 else None), None  # GitHub's second-granular stamps can put completed_at a second early
    else:
        queue_to = started
        if record_wall and job.get("record_start") and created <= T.ts(job["record_start"]) <= completed:
            queue_to = T.ts(job["record_start"])  # a dispatched job is `started` at GitHub when its identity accepts it: its queue wait runs on to the machine's start, as a record's own does
        queue, wall = (queue_to - created if attempt == 1 else None), completed - started
        if record_wall and job.get("wall_ms"):
            wall = job["wall_ms"] / 1000
    return Obs(job["id"], job["run_id"], job.get("head_sha") or run.get("head_sha") or "", job.get("head_branch") or run.get("head_branch") or "",
               fleet_or_label(job), job["conclusion"] == "success", queue, wall, job["conclusion"] == "timed_out", attempt, cancelled, job.get("name") or "",
               label_size(job.get("labels")))


def fleet_or_label(job):
    """T.fleet_of, which reads a started job's runner; a job cancelled while queued has no runner yet, so its superci-<n>cpu label counts."""
    f = T.fleet_of(job)
    if f == "other" and any(re.fullmatch(r"superci-\d+cpu", l) for l in job.get("labels") or []):
        return "superci"
    return f


def cancelled_by_fleet(jobs):
    """{fleet: (runs, jobs)} of the jobs GitHub ended as cancelled. They are not observations (no outcome), so they are reported, not measured."""
    runs, n = collections.defaultdict(set), collections.Counter()
    for j in jobs:
        if j.get("conclusion") == "cancelled":
            f = fleet_or_label(j)
            runs[f].add(j["run_id"])
            n[f] += 1
    return {f: (len(runs[f]), n[f]) for f in n}


def is_superci(job, group):
    """A job on superci's runner group; one cancelled in the queue has no runner yet, so its superci-<n>cpu label places it."""
    if job.get("runner_name") or job.get("runner_group_name"):
        return T.fleet_of(job) == "superci" and job.get("runner_group_name") == group
    return fleet_or_label(job) == "superci"


def wall_sample(obs, ceiling):
    """The wall times a fleet's wall quantiles are drawn from: successful runs, each timed_out run raised to the job's
    ceiling (a job GitHub ended at its timeout ran at least that long, whatever the clock says), so p90 sees it, and each job
    cancelled after it started at the time it ran, a lower bound."""
    return ([o.wall for o in obs if o.ok] + [o.wall if ceiling is None else max(o.wall, ceiling) for o in obs if o.timed_out]
            + [o.wall for o in obs if o.cancelled and o.wall is not None])


def queue_sample(obs):
    return [o.queue for o in obs if o.queue is not None]


def e2e_sample(obs, ceiling):
    """The queue + wall times E2E_ROW's quantiles are drawn from: wall_sample's legs (successes, timed-out ones raised to the ceiling, ones cancelled after they
    started: a lower bound) that also have a real queue wait. A rerun attempt keeps its first attempt's created_at, so its queue wait is None and it is not a
    sample: a leg's wall alone would be a time to a different start than every other sample's, on whichever fleet reran more, and a queue taken as 0 would read
    fast; the failures and wall rows still count it. A leg cancelled in the queue has a queue wait and no wall (it never ran, so no end-to-end time exists, and its
    queue alone would pull its half's median down with the cancels of a push that superseded it): the report-only queue rows still count it, as a lower bound."""
    out = []
    for o in obs:
        if o.queue is None or o.wall is None:
            continue
        if o.ok or o.cancelled:
            out.append(o.queue + o.wall)
        elif o.timed_out:
            out.append(o.queue + (o.wall if ceiling is None else max(o.wall, ceiling)))
    return out

# ---------------------------------------------------------------------------------------------------------------------
# A split's wall, shard by shard.
# ---------------------------------------------------------------------------------------------------------------------

_LEADING_LABEL = re.compile(r"\(\s*(?:superci-[\w-]+|blacksmith-[\w-]+)\s*,\s*")
_LABEL = re.compile(r"\s*,\s*(?:superci-[\w-]+|blacksmith-[\w-]+)(?=\s*[,)])")


def shard_key(name):
    """A leg's name without its fleet's label, so a superci leg and a Blacksmith leg of one shard have one key: `unit-tests (11, superci-8cpu, 8)` and
    `unit-tests (11, blacksmith-8vcpu-ubuntu-2404, 8)` are `unit-tests (11, 8)`. A name with no label is its own key."""
    return _LABEL.sub("", _LEADING_LABEL.sub("(", name or ""))


class DrawnP(float):
    """permutation_p's p-value, with the draws it rests on: `draws` of the `of` there were. `stopped` when it stopped early, so that its p is an estimate that
    only says p > alpha, and the row text must not print it as the p of every draw."""
    draws: int
    of: int

    def __new__(cls, p, draws=0, of=0):
        self = super().__new__(cls, p)
        self.draws, self.of = draws, of
        return self

    @property
    def stopped(self):
        return self.draws < self.of


def p_text(p, alpha):
    """A size's p for a wall row's value text: the p of every draw, or, for a test that stopped early, only what its stop says (p > alpha) and where it stopped."""
    if p.stopped:
        return f"p > {alpha:g}, stopped at {p.draws} of {p.of} draws"
    return f"p = {p:.3g}"


def permutation_p(S, B, ceiling, keys, margin, pct, alpha, row, permutations=PERMUTATIONS, stop_early=True, sample=wall_sample):
    """The one-sided run-permutation p-value that, over the shards `keys`, superci's `pct` wall percentile is above Blacksmith's by more than `margin`, for the
    legs `S` and `B` of one machine size (the two halves' Obs). `sample` is what a leg contributes (wall_sample, or e2e_sample for queue + wall).

    The statistic is the mean, over the shards of `keys` with legs on both sides, of log(superci's pct wall / Blacksmith's), each wall as wall_sample counts
    it, and superci's legs are first divided by 1 + margin, so the null is "superci is exactly at the margin". A run is all of its legs of the size on its
    half: the legs of one run share its weight (a big PR is slow in every shard), so the shards are not independent and the runs are what is exchanged. The
    null distribution is the statistic over `permutations` random reassignments of whole runs to the two halves, each half keeping its run count; the p-value
    is (1 + the assignments whose statistic is at least the observed) / (1 + permutations), the exact p-value of a randomisation test. The generator is seeded
    from the window's run ids and `row`, so a window read again has the same p. A shard with no leg on a side of an assignment drops out of that
    assignment's statistic.

    `alpha` is the p-value the caller fails at. Once exceedances make p > alpha certain (1 + k > alpha x (1 + permutations)) the draws stop: the verdict
    p <= alpha is the same as with all of them, and the p returned is the estimate from the draws made (a DrawnP, which says how many: p_text prints it as
    a bound). `stop_early=False` draws all of them. A FAIL, whose p is under alpha, always has every draw made. 1.0 when a side has no run or no shard has
    legs on both."""
    shards, unit_of = run_shards(S, B, ceiling, keys, margin, sample)
    n = len(unit_of)
    ns = {i for (half, _), i in unit_of.items() if half == 0}
    k_s = len(ns)
    if not 0 < k_s < n or not shards:
        return DrawnP(1.0)

    def stat(in_s):
        return shard_stat(shards, pct, in_s)

    observed = bytearray(1 if u in ns else 0 for u in range(n))
    t_obs = stat(observed)
    if t_obs is None:
        return DrawnP(1.0)
    rng = random.Random(int.from_bytes(hashlib.sha256(json.dumps([row, sorted(r for h, r in unit_of if h == 0), sorted(r for h, r in unit_of if h == 1)]).encode()).digest()[:8], "big"))
    units = range(n)
    over = done = 0
    for done in range(1, permutations + 1):
        in_s = bytearray(n)
        for u in rng.sample(units, k_s):
            in_s[u] = 1
        t = stat(in_s)
        if t is not None and t >= t_obs - 1e-12:
            over += 1
            if stop_early and 1 + over > alpha * (1 + permutations):
                break
    return DrawnP((1 + over) / (1 + done), done, permutations)


def run_shards(S, B, ceiling, keys, margin, sample=wall_sample):
    """permutation_p's legs: ([[(unit, wall), ...] for each shard of `keys` in key order], {(half, run id): unit}), superci's walls divided by 1 + margin."""
    keys = set(keys)
    walls = [(half, o.run_id, shard_key(o.name), w[0]) for half, obs in enumerate((S, B)) for o in obs if o.name for w in [sample([o], ceiling)] if w]
    unit_of = {u: i for i, u in enumerate(sorted({(half, run) for half, run, _, _ in walls}))}  # by half and run id, so the draws do not depend on the listing order
    legs = collections.defaultdict(list)
    for half, run, key, w in walls:
        if key in keys:
            legs[key].append((unit_of[(half, run)], w / (1 + margin) if half == 0 else w))
    return [legs[k] for k in sorted(legs)], unit_of


def shard_stat(shards, pct, in_s):
    """permutation_p's statistic for one assignment (in_s[unit] is 1 for superci's half): the mean over the shards with legs on both sides of log(superci's pct
    wall / Blacksmith's), or None when no shard has."""
    total = m = 0
    for pairs in shards:
        sv = [v for u, v in pairs if in_s[u]]
        bv = [v for u, v in pairs if not in_s[u]]
        if sv and bv:
            a, b = T.q(sv, pct), T.q(bv, pct)
            if a > 0 and b > 0:
                total += math.log(a / b)
                m += 1
    return total / m if m else None


def null_spread(S, B, ceiling, keys, pct, sample=wall_sample, draws=POWER_DRAWS):
    """(s, superci runs, Blacksmith runs): the spread one run adds to permutation_p's statistic over the shards `keys` (see POWER), measured on the window. Each
    leg is first divided by its shard's median on its own half, so what is left is the spread inside the halves and a real slowdown between them is not read
    as spread; then the statistic's standard deviation over `draws` random reassignments of those runs, the halves keeping their run counts, is s
    sqrt(1/n_s + 1/n_b). The generator is seeded by the window's run ids, so a window read again has the same s. None when a side has no run or no shard has
    legs on both."""
    shards, unit_of = run_shards(S, B, ceiling, keys, 0.0, sample)
    n = len(unit_of)
    ns = {i for (half, _), i in unit_of.items() if half == 0}
    k_s = len(ns)
    if not 0 < k_s < n or not shards:
        return None
    centred = []
    for pairs in shards:
        mid = {h: T.q([v for u, v in pairs if (u in ns) == h], 50) for h in (True, False) if any((u in ns) == h for u, _ in pairs)}
        centred.append([(u, v / mid[u in ns]) for u, v in pairs if mid[u in ns] > 0])
    rng = random.Random(int.from_bytes(hashlib.sha256(json.dumps(["power", sorted(r for _, r in unit_of)]).encode()).digest()[:8], "big"))
    stats = []
    for _ in range(draws):
        in_s = bytearray(n)
        for u in rng.sample(range(n), k_s):
            in_s[u] = 1
        t = shard_stat(centred, pct, in_s)
        if t is not None:
            stats.append(t)
    if len(stats) < 2:
        return None
    return statistics.pstdev(stats) / math.sqrt(1 / k_s + 1 / (n - k_s)), k_s, n - k_s


def runs_for_power(s, margin, alpha, power=POWER, slowdown=POWER_SLOWDOWN):
    """The runs a half with which a one-sided test at `alpha` catches a true `slowdown` with probability `power`, for a statistic whose spread is s per run:
    2 (z(1 - alpha) + z(power))^2 s^2 / d^2, d = log((1 + slowdown) / (1 + margin)), rounded up (see POWER)."""
    d = math.log((1 + slowdown) / (1 + margin))
    z = statistics.NormalDist().inv_cdf
    return math.ceil(2 * (z(1 - alpha) + z(power)) ** 2 * s * s / (d * d))


def spread_bound(s, runs, confidence=POWER_CONFIDENCE):
    """The upper `confidence` bound of a spread s measured over `runs` runs in two halves (runs - 2 degrees of freedom): s sqrt(df / chi2(1 - confidence, df)),
    the chi-square quantile by Wilson and Hilferty's approximation (within 1% from 3 degrees of freedom up). None under 3 degrees of freedom."""
    df = runs - 2
    if df < 3:
        return None
    z = statistics.NormalDist().inv_cdf(1 - confidence)
    chi2 = df * (1 - 2 / (9 * df) + z * math.sqrt(2 / (9 * df))) ** 3
    return s * math.sqrt(df / chi2)


def shard_floor(S, B):
    """The fewest paired shards a size's verdict may rest on: MIN_PAIRED_SHARDS, or the job's own shard count (every shard either half ran) when it has fewer."""
    return max(1, min(MIN_PAIRED_SHARDS, len({shard_key(o.name) for o in list(S) + list(B) if o.name})))


def shard_walls(obs, ceiling, sample=wall_sample):
    """{shard key: its wall sample (wall_sample's rule on the half's legs of the shard)} of one half, the legs that carry a name."""
    by = collections.defaultdict(list)
    for o in obs:
        if o.name:
            by[shard_key(o.name)].append(o)
    return {k: sample(v, ceiling) for k, v in by.items()}


def paired_shards(S, B, ceiling, sample=wall_sample):
    """[(key, ratio, superci median wall, its legs, Blacksmith median wall, its legs)] worst ratio first, for each shard with a wall sample on both
    halves (wall_sample's rule on each half's legs of the shard: successes, timed-out at the ceiling, cancelled-after-start lower bounds), and the
    keys seen on one half only: (superci only, Blacksmith only). A median that is 0 pairs nothing."""
    sw, bw = shard_walls(S, ceiling, sample), shard_walls(B, ceiling, sample)
    both = [k for k in sw if k in bw and sw[k] and bw[k] and T.q(sw[k], 50) > 0 and T.q(bw[k], 50) > 0]
    pairs = sorted(((k, T.q(sw[k], 50) / T.q(bw[k], 50), T.q(sw[k], 50), len(sw[k]), T.q(bw[k], 50), len(bw[k])) for k in both), key=lambda p: (-p[1], p[0]))
    return pairs, sorted(k for k in sw if sw[k] and k not in set(both)), sorted(k for k in bw if bw[k] and k not in set(both))


_SIZE = re.compile(r"(?:superci-(\d+)cpu|blacksmith-(\d+)vcpu)\b")


def shard_size(name):
    """The machine size a leg's name carries in its fleet's label (`superci-8cpu` and `blacksmith-8vcpu-ubuntu-2404` are both `8cpu`), or "" for none."""
    m = _SIZE.search(name or "")
    return f"{m.group(1) or m.group(2)}cpu" if m else ""


def label_size(labels):
    """The machine size of a runner label (`superci-4cpu`, `superci-4cpu-2` and `blacksmith-4vcpu-ubuntu-2404` are all `4cpu`), the first label of `labels` that has one, or "" for none."""
    return next((s for s in (shard_size(l) for l in labels or []) if s), "")


def leg_size(o):
    """A leg's machine size: the one its name carries (`unit-tests (3, superci-8cpu, 8)`), else the one of its runner label (mind-snapshot and verify-tools name no size), else "".
    A shard is of the size of its first leg in size_of's order, superci's half first: the size the split judges is the one superci runs it on."""
    return shard_size(o.name) or o.size


def size_p(S, B, ceiling, size_of, size, pairs, margin, pct, alpha, row, sample=wall_sample):
    """permutation_p of the shards `pairs` of one machine size: the runs of that size, the legs of the half that are of that size, and a seed per row and size."""
    of_size = lambda obs: [o for o in obs if o.name and size_of.get(shard_key(o.name)) == size]
    return permutation_p(of_size(S), of_size(B), ceiling, [p[0] for p in pairs], margin, pct, alpha, f"{row}/{size}", sample=sample)


@dataclasses.dataclass(frozen=True)
class SizeResult:
    """What a split wall row concluded about one machine size, for ramp_row: how many shards it had, whether it judged the size (enough shards, and each half
    min_runs runs with legs of that size among them) and, if it did, whether it FAILed it. `short_runs` is (superci runs, Blacksmith runs, the runs it needed a
    half) when the size had its shards and the runs of its legs, not the shards, were short. `floor` is the shards it needed (shard_floor)."""
    size: str
    shards: int
    judged: bool
    failed: bool
    short_runs: "tuple | None" = None
    floor: int = MIN_PAIRED_SHARDS


def size_runs(S, B, ceiling, by_size, sample=wall_sample):
    """{size: (superci runs, Blacksmith runs)} of a split wall row's sizes: each half's distinct runs with a wall sample (wall_sample: a success, a timeout, a
    job cancelled after it started) on at least one of the size's paired shards, the runs permutation_p exchanges that move its statistic. A run without such
    a leg is not an observation of the size: megpt-mono's PR runs have no 4cpu leg, so a window of 12 runs a half can hold 8 runs of 4cpu, which no run
    permutation can bring under the alpha (C(8, 4) = 70 assignments, a least p of 0.014); and a run whose legs of the size all failed has no wall to draw."""
    out = {}
    for size, ps in by_size.items():
        keys = {p[0] for p in ps}
        out[size] = tuple(len({o.run_id for o in h if o.name and shard_key(o.name) in keys and sample([o], ceiling)}) for h in (S, B))
    return out


def judged_sizes(S, B, ceiling, by_size, min_runs, sample=wall_sample, size_of=None, pct=50, margin=WALL_MARGIN):
    """(the shard floor, the sizes with that many shards paired, the runs of each size's shards (size_runs), the runs each of them needs a half, the sizes of
    the second that also have those runs on each half: the ones a split wall row judges). Both wall rows read their sizes through here, so one rule holds for
    the two. The floor is shard_floor's; a job under MIN_PAIRED_SHARDS shards needs, per size, the runs power_need derives (POWER), never under min_runs."""
    floor = shard_floor(S, B)
    enough = {size: ps for size, ps in sorted(by_size.items()) if len(ps) >= floor}
    runs = size_runs(S, B, ceiling, enough, sample)
    need = {size: min_runs for size in enough}
    if floor < MIN_PAIRED_SHARDS:
        base = [size for size in enough if min(runs[size]) >= min_runs]
        alpha = FALSE_ROLLBACK_RATE / max(1, len(base))
        for size in base:
            need[size] = power_need(S, B, ceiling, size_of or {}, size, enough[size], margin, pct, alpha, min_runs, sample)
    return floor, enough, runs, need, {size: ps for size, ps in enough.items() if min(runs[size]) >= need[size]}


def power_need(S, B, ceiling, size_of, size, pairs, margin, pct, alpha, min_runs, sample=wall_sample):
    """The runs a half one size of a job under MIN_PAIRED_SHARDS shards needs before it is judged: runs_for_power at the upper POWER_CONFIDENCE bound of the
    window's own spread (null_spread, spread_bound), never under min_runs. A window whose spread cannot be measured needs nothing more than min_runs (a side with no run is already short of them)."""
    of_size = lambda obs: [o for o in obs if o.name and size_of.get(shard_key(o.name)) == size]
    got = null_spread(of_size(S), of_size(B), ceiling, [p[0] for p in pairs], pct, sample)
    if got is None:
        return min_runs
    s, n_s, n_b = got
    bound = spread_bound(s, n_s + n_b)
    return min_runs if bound is None else max(min_runs, runs_for_power(bound, margin, alpha))


def size_note(size, g, k, pv, alpha, runs, min_runs, floor=MIN_PAIRED_SHARDS):
    """One size's text in a split wall row's value: its ratio over its shards, then its p, or why it is not judged (min_runs: the runs it needs a half)."""
    if pv is not None:
        return f"{size or 'unsized'} {g:.3f}x over {k} ({p_text(pv, alpha)})"
    if runs:
        return f"{size or 'unsized'} {g:.3f}x over {k} ({runs[0]} and {runs[1]} runs with {size or 'unsized'} legs, under {min_runs} a half: not judged)"
    return f"{size or 'unsized'} {g:.3f}x over {k} (under {floor}: not judged)"


def runs_short(runs, min_runs, need=None):
    """The sizes of a row that had their shards and too few runs, as a phrase: `10 runs a half with its legs (4cpu: 4 and 4)`; where a size of a job under
    MIN_PAIRED_SHARDS shards needs more (power_need), each size's need and why."""
    need = need or {}
    if all(need.get(size, min_runs) == min_runs for size in runs):
        return f"{min_runs} runs a half with its legs (" + ", ".join(f"{size or 'unsized'}: {a} and {b}" for size, (a, b) in runs.items()) + ")"
    return ("the runs a half its legs need (" + ", ".join(f"{size or 'unsized'}: {a} and {b} of {need.get(size, min_runs)}" for size, (a, b) in runs.items())
            + f"; under {MIN_PAIRED_SHARDS} shards, the runs that catch a true {100 * POWER_SLOWDOWN:g}% slowdown at {POWER:g} power at this window's spread)")


def size_results(by_size, judged, enough, per, alpha, runs, need, floor=MIN_PAIRED_SHARDS):
    """A SizeResult for each size of `by_size`, from the p-values `per` the row computed (size -> (ratio, shards, p or None)); nothing is tested again."""
    return tuple(SizeResult(size, len(ps), size in judged, size in judged and per[size][2] <= alpha,
                            (*runs[size], need[size]) if size in enough and size not in judged else None, floor) for size, ps in sorted(by_size.items()))


def shard_wall_row(S, B, ceiling, min_runs=MIN_SHARD_RUNS, sample=wall_sample, name=SHARD_ROW, margin=WALL_MARGIN, what="wall", slow_who="superci is"):
    """The split's wall row (SHARD_ROW), and, with the `sample`, `name`, `margin`, `what` and `slow_who` e2e_row passes, its queue + wall row, which is this rule on
    another sample: the per-shard superci/Blacksmith ratios, judged size by size (4cpu shards apart from 8cpu ones: superci's sizes are
    separate sets, and a faster 8cpu set must not hide a slower 4cpu one). It FAILs when, for any size with MIN_PAIRED_SHARDS shards paired, a one-sided
    run-permutation test (permutation_p) says that size's ratios are above 1 + WALL_MARGIN at FALSE_ROLLBACK_RATE divided by the sizes judged (so the row's
    false-rollback rate stays at FALSE_ROLLBACK_RATE), and is NOISE until some size is judged: has MIN_PAIRED_SHARDS shards paired and, on each half, min_runs runs with a leg of those shards (a size short of the
    runs is "not judged", and cannot FAIL, whatever the half's other sizes have). The detail is the worst
    MAX_SHARD_LINES shards and how many were paired."""
    pairs, only_s, only_b = paired_shards(S, B, ceiling, sample)
    size_of = {}
    for o in list(S) + list(B):
        if o.name:
            size_of.setdefault(shard_key(o.name), leg_size(o))
    by_size = collections.defaultdict(list)
    for pr in pairs:
        by_size[size_of.get(pr[0], "")].append(pr)
    n = len(pairs)
    th = f"run-permutation p > {FALSE_ROLLBACK_RATE:g} that per-shard median {what} ratio (superci / Blacksmith) is over {1 + margin:g}"
    ns, nb = (len({o.run_id for o in h if not o.cancelled}) for h in (S, B))
    detail = (f"{n} shards paired of {n + len(only_s) + len(only_b)} seen ({len(only_s)} on superci only, {len(only_b)} on Blacksmith only); worst ratios first:",
              *(f"{k}: superci {ms:.1f} s ({cs} legs) / Blacksmith {mb:.1f} s ({cb} legs) = {r:.3f}x" for k, r, ms, cs, mb, cb in pairs[:MAX_SHARD_LINES]),
              *((f"... and {n - MAX_SHARD_LINES} more",) if n > MAX_SHARD_LINES else ()))
    if not n:
        return Row(name, "0 shards paired", th, NOISE, f"not enough shards paired yet: none of {shard_floor(S, B)} (a shard needs legs on both halves)", detail)
    gm = math.exp(sum(math.log(p[1]) for p in pairs) / n)
    floor, enough, runs, need, judged = judged_sizes(S, B, ceiling, by_size, min_runs, sample, size_of, 50, margin)
    alpha = FALSE_ROLLBACK_RATE / max(1, len(judged))
    per = {}
    for size, ps in sorted(by_size.items()):
        per[size] = (math.exp(sum(math.log(x[1]) for x in ps) / len(ps)), len(ps),
                     size_p(S, B, ceiling, size_of, size, ps, margin, 50, alpha, name, sample) if size in judged else None)
    value = f"geometric mean {gm:.3f}x over {n} shards; " + ", ".join(size_note(size, g, k, pv, alpha, runs.get(size), need.get(size, min_runs), floor) for size, (g, k, pv) in per.items())
    sizes = size_results(by_size, judged, enough, per, alpha, runs, need, floor)
    if not enough:
        return Row(name, value, th, NOISE, f"not enough shards paired yet: no size has {floor} (most: {max(len(ps) for ps in by_size.values())})", detail, sizes)
    if min(ns, nb) < min_runs:
        return Row(name, value, th, NOISE, f"not enough runs yet: the halves have {ns} superci and {nb} Blacksmith runs, under {min_runs} each", detail, sizes)
    if not judged:
        return Row(name, value, th, NOISE, "not enough runs yet: no size has " + runs_short(runs, min_runs, need), detail, sizes)
    slow = [size for size in judged if per[size][2] <= alpha]
    if slow:
        return Row(name, value, th, FAIL, f"{slow_who} slower than chance allows on " + ", ".join(f"{size or 'unsized'} ({per[size][0]:.3f}x, p = {per[size][2]:.3g})" for size in slow)
                   + f": over {1 + margin:g} at {alpha:g} ({FALSE_ROLLBACK_RATE:g} over {len(judged)} size{'s' if len(judged) != 1 else ''})", detail, sizes)
    return Row(name, value, th, PASS, "", detail, sizes)


def e2e_row(S, B, ceiling, min_runs=MIN_SHARD_RUNS):
    """The split's queue + wall row (E2E_ROW): shard_wall_row's rule (per machine size, a one-sided run-permutation test of the per-shard median ratios, the size's run
    floor, Bonferroni over the sizes judged, NOISE until some size is judged) on the time from GitHub's created_at to the end of the leg, queue wait plus wall
    (e2e_sample), against 1 + E2E_MARGIN. Its tail is e2e_tail_row, the same sample's per-shard p90."""
    return shard_wall_row(S, B, ceiling, min_runs, e2e_sample, E2E_ROW, E2E_MARGIN, "queue + wall", "superci's queue + wall is")


def tail_pairs(S, B, ceiling, min_legs=MIN_TAIL_LEGS, sample=wall_sample):
    """[(key, ratio, superci p90 wall, its legs, Blacksmith p90 wall, its legs)] worst ratio first, for each shard with at least `min_legs` wall samples on both
    halves (a p90 of fewer is one or two legs), and the number of shards paired by their medians that were left out for having fewer."""
    sw, bw = shard_walls(S, ceiling, sample), shard_walls(B, ceiling, sample)
    both = [k for k in sw if k in bw and sw[k] and bw[k] and T.q(sw[k], 50) > 0 and T.q(bw[k], 50) > 0]
    keep = [k for k in both if len(sw[k]) >= min_legs and len(bw[k]) >= min_legs and T.q(bw[k], 90) > 0]
    pairs = sorted(((k, T.q(sw[k], 90) / T.q(bw[k], 90), T.q(sw[k], 90), len(sw[k]), T.q(bw[k], 90), len(bw[k])) for k in keep), key=lambda p: (-p[1], p[0]))
    return pairs, len(both) - len(keep)


def e2e_tail_row(S, B, ceiling, min_runs=MIN_SHARD_RUNS):
    """The split's queue + wall tail row (E2E_TAIL_ROW): tail_row's rule on queue + wall (e2e_sample), against 1 + E2E_MARGIN. It falls out of tail_row's code, and it is a
    rollback row: a share of legs that wait for a cold machine shows in the p90 of queue + wall, which the median does not see."""
    return tail_row(S, B, ceiling, min_runs, e2e_sample, E2E_TAIL_ROW, E2E_MARGIN, "queue + wall", "superci's queue + wall tail is")


def tail_row(S, B, ceiling, min_runs=MIN_SHARD_RUNS, sample=wall_sample, name=TAIL_ROW, margin=TAIL_MARGIN, what="wall", slow_who="superci's tail is"):
    """The split's tail row (TAIL_ROW; E2E_TAIL_ROW is the same on queue + wall), judged as shard_wall_row judges the median: per size, over the shards with MIN_TAIL_LEGS legs on both halves, FAIL when a
    run-permutation test says superci's p90 / Blacksmith's p90 ratios are above 1 + TAIL_MARGIN at FALSE_ROLLBACK_RATE divided by the sizes judged; NOISE
    until some size is judged (shard_wall_row's rule: MIN_PAIRED_SHARDS such shards and min_runs runs of them on each half). The detail is the worst MAX_SHARD_LINES shards."""
    pairs, short = tail_pairs(S, B, ceiling, sample=sample)
    size_of = {}
    for o in list(S) + list(B):
        if o.name:
            size_of.setdefault(shard_key(o.name), leg_size(o))
    by_size = collections.defaultdict(list)
    for pr in pairs:
        by_size[size_of.get(pr[0], "")].append(pr)
    n = len(pairs)
    th = f"run-permutation p > {FALSE_ROLLBACK_RATE:g} that per-shard p90 {what} ratio (superci / Blacksmith) is over {1 + margin:g}"
    ns, nb = (len({o.run_id for o in h if not o.cancelled}) for h in (S, B))
    detail = (f"{n} shards judged on their p90 ({short} paired shards left out for under {MIN_TAIL_LEGS} legs on a half); worst ratios first:",
              *(f"{k}: superci p90 {ms:.1f} s ({cs} legs) / Blacksmith p90 {mb:.1f} s ({cb} legs) = {r:.3f}x" for k, r, ms, cs, mb, cb in pairs[:MAX_SHARD_LINES]),
              *((f"... and {n - MAX_SHARD_LINES} more",) if n > MAX_SHARD_LINES else ()))
    if not n:
        return Row(name, "0 shards with enough legs", th, NOISE, f"not enough shards yet: none of {shard_floor(S, B)} has {MIN_TAIL_LEGS} legs on both halves", detail)
    floor, enough, runs, need, judged = judged_sizes(S, B, ceiling, by_size, min_runs, sample, size_of, 90, margin)
    alpha = FALSE_ROLLBACK_RATE / max(1, len(judged))
    per = {}
    for size, ps in sorted(by_size.items()):
        per[size] = (math.exp(sum(math.log(x[1]) for x in ps) / len(ps)), len(ps),
                     size_p(S, B, ceiling, size_of, size, ps, margin, 90, alpha, name, sample) if size in judged else None)
    value = "p90 ratio " + ", ".join(size_note(size, g, k, pv, alpha, runs.get(size), need.get(size, min_runs), floor) for size, (g, k, pv) in per.items())
    sizes = size_results(by_size, judged, enough, per, alpha, runs, need, floor)
    if not enough:
        return Row(name, value, th, NOISE, f"not enough shards yet: no size has {floor} with {MIN_TAIL_LEGS} legs on both halves (most: {max(len(ps) for ps in by_size.values())})", detail, sizes)
    if min(ns, nb) < min_runs:
        return Row(name, value, th, NOISE, f"not enough runs yet: the halves have {ns} superci and {nb} Blacksmith runs, under {min_runs} each", detail, sizes)
    if not judged:
        return Row(name, value, th, NOISE, "not enough runs yet: no size has " + runs_short(runs, min_runs, need), detail, sizes)
    slow = [size for size in judged if per[size][2] <= alpha]
    if slow:
        return Row(name, value, th, FAIL, f"{slow_who} slower than chance allows on " + ", ".join(f"{size or 'unsized'} ({per[size][0]:.3f}x, p = {per[size][2]:.3g})" for size in slow)
                   + f": p90 over {1 + margin:g} at {alpha:g} ({FALSE_ROLLBACK_RATE:g} over {len(judged)} size{'s' if len(judged) != 1 else ''})", detail, sizes)
    return Row(name, value, th, PASS, "", detail, sizes)

@dataclasses.dataclass(frozen=True)
class SizeFailures:
    """The failures row's reading of one machine size, for ramp_row and the `sizes-json` line: the runs of each half that carry a leg of the size (cancelled legs are no
    runs), those with a failed leg (`failed`) and those left after the excusals (`counted`: a superci failure Blacksmith shares on the commit or whose failing tests main
    has red, a Blacksmith main failure only of such tests). `p` is Fisher's exact p that superci's counted failed runs are as many by chance, None when Blacksmith has
    fewer than min_runs runs of the size (the floor then allows MIN_ALLOWED_FAILED_RUNS). `ok`: the row passes at this size; `short`: under MIN_RUNS_PER_SIZE superci runs."""
    size: str
    s_runs: int = 0
    s_failed: int = 0
    s_counted: int = 0
    b_runs: int = 0
    b_failed: int = 0
    b_counted: int = 0
    p: "float | None" = None
    ok: bool = True
    short: bool = True

    @property
    def problem(self):
        """Why the size is not ready on its failures, or "" (the ramp row's note): a failing size and a short one say so, both when both."""
        why = []
        if not self.ok:
            how = f"Fisher p {self.p:.3g}" if self.p is not None else f"Blacksmith has {self.b_runs} runs of it, so at most {MIN_ALLOWED_FAILED_RUNS} may fail"
            why.append(f"FAIL ({self.s_counted} of {self.s_runs} superci runs failed against Blacksmith's {self.b_counted} of {self.b_runs}; {how})")
        if self.short:
            why.append(f"not judged ({self.s_runs} superci runs with its legs, under {MIN_RUNS_PER_SIZE})")
        return ", ".join(why)


def size_name(o):
    return leg_size(o) or "unsized"


def size_order(size):
    return (int(size[:-3]) if size[:-3].isdigit() else 10 ** 9, size)


def failures_by_size(S_done, counted, B_done, b_failed, b_counted, min_runs):
    """A SizeFailures for each machine size of superci's legs: the failures row's own test (split_excess_p, MIN_ALLOWED_FAILED_RUNS, FALSE_ROLLBACK_RATE, the same
    excusals, which are already in `counted` and `b_counted`) over the runs that carry a leg of the size on each half. Pure."""
    out = []
    for size in sorted({size_name(o) for o in S_done}, key=size_order):
        runs = lambda obs: {o.run_id for o in obs if size_name(o) == size}
        s_runs, s_failed, s_counted = runs(S_done), runs([o for o in S_done if not o.ok]), runs(counted)
        b_runs, b_failed_runs, b_counted_runs = runs(B_done), runs(b_failed), runs(b_counted)
        if len(b_runs) < min_runs:  # a Blacksmith half of a few runs knows no rate: the floor, as against a clean baseline
            p, ok = None, len(s_counted) <= min(MIN_ALLOWED_FAILED_RUNS, len(s_runs))
        else:
            p = split_excess_p(len(s_counted), len(s_runs), len(b_counted_runs), len(b_runs))
            ok = len(s_counted) <= MIN_ALLOWED_FAILED_RUNS or p > FALSE_ROLLBACK_RATE
        out.append(SizeFailures(size, len(s_runs), len(s_failed), len(s_counted), len(b_runs), len(b_failed_runs), len(b_counted_runs), p, ok, len(s_runs) < MIN_RUNS_PER_SIZE))
    return tuple(out)


def sizes_json(rows):
    """The `sizes-json` line's JSON, for what reads the gate's output (the fast rule of the canary): each size's runs, failed runs and counted runs on both fleets,
    whether its failures row passes and whether it has MIN_RUNS_PER_SIZE superci runs, and the ramp row's reading. None when the rows have no failures-by-size."""
    row = next((r for r in rows if r.name == "failures (superci)"), None)
    if row is None or not row.sizes:
        return None
    ramp = next((r for r in rows if r.name == RAMP_ROW), None)
    return json.dumps({"v": 1, "min_runs_per_size": MIN_RUNS_PER_SIZE, "ramp": None if ramp is None else {"ready": ramp.status == PASS, "note": ramp.note},
                       "sizes": {x.size: {"superci": {"runs": x.s_runs, "failed": x.s_failed, "counted": x.s_counted},
                                          "blacksmith": {"runs": x.b_runs, "failed": x.b_failed, "counted": x.b_counted},
                                          "p": x.p, "ok": x.ok, "short": x.short} for x in row.sizes}}, sort_keys=True, separators=(",", ":"))


def ramp_row(S, rows):
    """The split's ramp readiness row (RAMP_ROW), from the legs of the superci half and the two rollback rows' SizeResults (nothing is judged again): every machine
    size with a superci leg in the window is ready when the queue + wall row judged it and did not FAIL it, and the queue + wall tail row did the same (the report-only wall rows do not gate it). PASS when
    every size is ready; else NOISE, and the note names each size and what it lacks. It is in no ROLLBACK_ROWS: the wall rows act on a FAIL, this row only says
    whether the job may go from its split to full."""
    by = {r.name: r for r in rows}
    sizes = sorted({leg_size(o) or "unsized" for o in S if o.name}, key=lambda s: (int(s[:-3]) if s[:-3].isdigit() else 10 ** 9, s))
    th = (f"every size on superci's half judged on the queue + wall rows, median and tail ({MIN_PAIRED_SHARDS} shards, {MIN_SHARD_RUNS} runs a half) and neither FAIL; "
          f"and its failures judged per size ({MIN_RUNS_PER_SIZE} superci runs with its legs) and not FAIL")
    if not sizes:
        return Row(RAMP_ROW, "no sizes", th, NOISE, "not ready: no superci leg with a machine size in the window")
    shard_label = {E2E_ROW: "shards paired with a queue wait", E2E_TAIL_ROW: f"shards with {MIN_TAIL_LEGS} legs a half"}
    by_failures = {x.size: x for x in (by["failures (superci)"].sizes if "failures (superci)" in by else ())}
    states, lacks, ok = [], [], []
    for size in sizes:
        mine = []
        for name, short in ((E2E_ROW, "queue + wall"), (E2E_TAIL_ROW, "queue + wall tail")):
            row = by.get(name)
            res = next((x for x in (row.sizes if row else ()) if (x.size or "unsized") == size), None)
            if res and res.judged:
                mine.append((short, "FAIL" if res.failed else "PASS", f"{short} FAIL" if res.failed else ""))
            elif res and res.short_runs:
                ns, nb, need = res.short_runs
                mine.append((short, "not judged", f"{short} not judged ({ns} superci and {nb} Blacksmith runs with {size} legs, under {need} a half)"))
            else:
                mine.append((short, "not judged", f"{short} not judged ({res.shards if res else 0} of {res.floor if res else MIN_PAIRED_SHARDS} {shard_label[name]})"))
        fails = by_failures.get(size) or SizeFailures(size)
        # A size whose failures pass says nothing more (the value is as it was), and one short of runs that the wall rows did not judge either is named by them: the
        # same shortage is not told twice. A size that FAILs is always said.
        if fails.problem and (not fails.ok or all(state != "not judged" for _, state, _ in mine)):
            mine.append(("failures", "FAIL" if not fails.ok else "not judged", f"failures {fails.problem}"))
        states.append(f"{size}: " + ", ".join(f"{short} {state}" for short, state, _ in mine))
        why = ", ".join(w for _, _, w in mine if w)
        lacks.append(f"{size} {why}" if why else f"{size} ready")
        ok.append(not why)
    ready = all(ok)
    return Row(RAMP_ROW, "; ".join(states), th, PASS if ready else NOISE, "" if ready else "not ready: " + "; ".join(lacks))



# ---------------------------------------------------------------------------------------------------------------------
# Gate 1: speed parity of one job.
# ---------------------------------------------------------------------------------------------------------------------

def excused(f, everything):
    """A failure that Blacksmith has on the same commit does not count against superci. Main's run of the commit is Blacksmith's
    observation (main runs on Blacksmith). A failure on superci never excuses another, main's included: that is the plane's own."""
    return any(o.job_id != f.job_id and not o.ok and not o.cancelled and o.sha == f.sha and o.fleet == "blacksmith" for o in everything)


def run_failure_allowance(n, p, alpha=FALSE_ROLLBACK_RATE):
    """The most failed runs out of n a healthy superci shows without rolling back: the smallest k with P(X > k) <= alpha for
    X ~ Binomial(n, p), p Blacksmith's per-run failure rate, summed exactly with math.comb, never below MIN_ALLOWED_FAILED_RUNS (nor above
    n). p = 0 gives the floor (the exact bound, 0, would send a job back on one red run against a clean baseline); p = 1 gives n (every
    run is expected to fail, nothing can exceed it). Each term is taken in log space (lgamma): math.comb(n, i) as a float overflows from
    n = 1,030, which a long canary's window reaches."""
    if n <= 0:
        return 0
    p = min(max(p, 0.0), 1.0)
    if p == 0.0:
        return min(MIN_ALLOWED_FAILED_RUNS, n)
    if p == 1.0:
        return n
    log_p, log_q, log_n = math.log(p), math.log1p(-p), math.lgamma(n + 1)
    tail = 0.0  # P(X > k), summed from the top so the small terms are not lost
    for k in range(n, -1, -1):
        term = math.exp(log_n - math.lgamma(k + 1) - math.lgamma(n - k + 1) + k * log_p + (n - k) * log_q)
        if tail + term > alpha:
            return min(max(k, MIN_ALLOWED_FAILED_RUNS), n)
        tail += term
    return min(MIN_ALLOWED_FAILED_RUNS, n)


def binomial_two_sided_p(k, n, p):
    """The exact two-sided p-value of k successes in n trials of probability p: the sum of every outcome no likelier than k's (1e-7 relative slack for
    float noise). Each term in log space (lgamma), as run_failure_allowance's. 1.0 for n <= 0."""
    if n <= 0:
        return 1.0
    p = min(max(p, 0.0), 1.0)
    if p in (0.0, 1.0):
        return 1.0 if k == round(n * p) else 0.0
    log_p, log_q, log_n = math.log(p), math.log1p(-p), math.lgamma(n + 1)
    pmf = lambda i: math.exp(log_n - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q)
    at_k = pmf(k)
    return min(1.0, sum(x for x in map(pmf, range(n + 1)) if x <= at_k * (1 + 1e-7)))


def run_fleets(jobs):
    """{run id: the set of fleets (superci, blacksmith) its legs ran on}, over the legs given (every attempt). A leg on neither (another runner, or none
    known) and a leg with no run id are in no run's set. Pure."""
    out = collections.defaultdict(set)
    for j in jobs:
        f = fleet_or_label(j)
        if j.get("run_id") and f in ("superci", "blacksmith"):
            out[j["run_id"]].add(f)
    return out


def split_rows(percent, by_run):
    """The two report-only rows of a split (SPLIT_ROWS) from run_fleets' answer. A run whose legs ran on both fleets is a routing fault: it is in neither
    half, and the row lists it. The ratio is superci's share of the runs in the halves against `percent`, an exact two-sided binomial test at
    FALSE_ROLLBACK_RATE. Neither rolls a canary back (they are not ROLLBACK_ROWS): the failures row cannot see a skewed split, and a job sent back to
    Blacksmith does not repair megpt-mono's routing. Pure."""
    both = sorted(r for r, f in by_run.items() if len(f) > 1)
    s = sum(1 for f in by_run.values() if f == {"superci"})
    b = sum(1 for f in by_run.values() if f == {"blacksmith"})
    rows = [Row(ROUTING_ROW, f"{len(both)} of {s + b + len(both)} runs", "0", PASS if not both else FAIL,
                "" if not both else f"run {', '.join(map(str, both[:5]))}{' ...' if len(both) > 5 else ''}: legs on both fleets, so in neither half. The routing of SUPERCI_JOBS is broken, "
                f"which is not harm to superci's jobs: report-only, no rollback; the first thing to fix")]
    n = s + b
    if not n:
        return rows + [Row(RATIO_ROW, "0 of 0 runs", f"{percent}% to superci", NOISE, "no run in either half: add runs")]
    pv = binomial_two_sided_p(s, n, percent / 100)
    th = f"{percent}% to superci (two-sided binomial p >= {FALSE_ROLLBACK_RATE:g})"
    return rows + [Row(RATIO_ROW, f"{s} of {n} runs = {100 * s / n:.1f}% (p = {pv:.3g})", th, PASS if pv >= FALSE_ROLLBACK_RATE else FAIL,
                       "" if pv >= FALSE_ROLLBACK_RATE else f"the split is not {percent}%: megpt-mono's routing, report-only, no rollback (the failures row cannot see it)")]


def split_excess_p(s_failed, s_runs, b_failed, b_runs):
    """Fisher's exact one-sided p-value that the superci half's failed runs are this many or more by chance, given both halves' runs and their
    failed runs together (Hypergeometric: of s_runs + b_runs runs, s_failed + b_failed failed, the s_runs superci drew). A split's two halves ran in
    the same window on the same mix of PRs, so the question is whether superci's half fails more than Blacksmith's; unlike a binomial bound at the
    Blacksmith half's rate, it weighs how little a small half knows on both sides (a 1-of-4 Blacksmith half is not a 25% rate)."""
    n, k = s_runs + b_runs, s_failed + b_failed
    if s_runs <= 0 or s_failed <= 0:
        return 1.0
    total = math.comb(n, s_runs)
    return sum(math.comb(k, i) * math.comb(n - k, s_runs - i) for i in range(s_failed, min(k, s_runs) + 1)) / total


def run_medians(obs, ceiling, sample):
    """{run id: the median of the sample's values over the run's legs}: the run-level sample a plain key's p50 rows are tested on (the legs of a run share its
    weight, so a run is one observation, as run_spread reads it). A run with no value in the sample is left out."""
    by = collections.defaultdict(list)
    for o in obs:
        by[o.run_id] += sample([o], ceiling)
    return {run: T.q(v, 50) for run, v in by.items() if v}


def margin_p(S, B, ceiling, sample, margin, alpha, row, permutations=PERMUTATIONS):
    """The one-sided run-permutation p-value that superci's runs are slower than Blacksmith's by more than `margin`, for the legs S and B of a plain key (a superci
    window and an earlier Blacksmith baseline, so no shard of one has a pair in the other). The sample is each run's median (run_medians), superci's divided by
    1 + margin so that the null is "superci is exactly at the margin"; the statistic is the sum of superci's ranks among all the runs (Wilcoxon's, ties at their
    mean rank). Not a median, which is the same for every assignment with the majority of the slow runs on a side, so a clean step between the halves could not
    reach p = 0.01 even at 20 runs a half (p = 0.375 in the test that found it); and not a mean, which one Blacksmith run that waited 317 s (the Nov 25 verify-tools
    window has three over 90 s) lifts until a queue 4x Blacksmith's is no longer beyond chance. Whole runs are exchanged between the halves, each half keeping its run
    count, and the p-value is (1 + the draws whose statistic is at least the observed) / (1 + draws), as permutation_p's. The draws stop once p > alpha is certain
    (a DrawnP says so), and the generator is seeded from the window's run ids and `row`. 1.0 when a half has no run."""
    sv, bv = run_medians(S, ceiling, sample), run_medians(B, ceiling, sample)
    if not sv or not bv:
        return DrawnP(1.0)
    values = [v / (1 + margin) for _, v in sorted(sv.items())] + [v for _, v in sorted(bv.items())]
    n, k = len(values), len(sv)
    order = sorted(range(n), key=values.__getitem__)
    rank, i = [0.0] * n, 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        for x in order[i:j + 1]:
            rank[x] = (i + j) / 2 + 1
        i = j + 1
    t_obs = sum(rank[:k])
    rng = random.Random(int.from_bytes(hashlib.sha256(json.dumps([row, sorted(sv), sorted(bv)]).encode()).digest()[:8], "big"))
    over = done = 0
    for done in range(1, permutations + 1):
        if sum(rank[x] for x in rng.sample(range(n), k)) >= t_obs - 1e-9:
            over += 1
            if 1 + over > alpha * (1 + permutations):
                break
    return DrawnP((1 + over) / (1 + done), done, permutations)


def plain_median_row(name, S, B, ceiling, sample, noise, sv, bv, min_runs=MIN_RUNS, margin=E2E_MARGIN, alpha=FALSE_ROLLBACK_RATE):
    """A plain key's p50 row (`wall p50`, `queue wait p50`): superci's pooled p50 `sv` at most Blacksmith's p50 `bv` x (1 + margin), the split's E2E_MARGIN: a
    slowdown under it is not a rollback, whatever it is next to Blacksmith's own spread. A pass whose margin is inside the run-to-run spread `noise` is still
    NOISE (at_most). An over-the-margin median FAILs only when both halves have min_runs runs and margin_p says it is beyond chance at `alpha`
    (FALSE_ROLLBACK_RATE, as every split row): short of runs, or within chance, it is NOISE, which the canary never rolls back on."""
    bp, sp = T.q(bv, 50), T.q(sv, 50)
    bound = None if bp is None else bp * (1 + margin)
    row = at_most(name, sp, bound, f"<= B p50 {bp:.1f} s x {1 + margin:g}" if bp is not None else "<= B p50 x 1.1", noise)
    if row.status != FAIL or bound is None or sp is None:
        return row
    ns, nb = len(run_medians(S, ceiling, sample)), len(run_medians(B, ceiling, sample))
    if min(ns, nb) < min_runs:
        return dataclasses.replace(row, status=NOISE, note=f"{row.note}, but {ns} superci and {nb} Blacksmith runs are under {min_runs} each: too few to tell it from chance")
    p = margin_p(S, B, ceiling, sample, margin, alpha, name)
    if p > alpha:
        return dataclasses.replace(row, status=NOISE, note=f"{row.note}, but not beyond chance over the {margin:.0%} margin ({p_text(p, alpha)}, {ns} and {nb} runs)")
    return dataclasses.replace(row, note=f"{row.note}; beyond chance over the {margin:.0%} margin ({p_text(p, alpha)}, {ns} and {nb} runs)")


def run_legs(obs, ceiling, sample):
    """{run id: the sample's values over the run's legs, in leg order}: the units tail_margin_p exchanges. A run with no value in the sample is left out."""
    by = collections.defaultdict(list)
    for o in obs:
        by[o.run_id] += sample([o], ceiling)
    return {run: v for run, v in by.items() if v}


def upper_mean(values, share):
    """The mean of the slowest `share` of the values (at least one): the tail a p90 sits in."""
    v = sorted(values)
    k = max(1, math.ceil(len(v) * share))
    return sum(v[-k:]) / k


def tail_margin_p(S, B, ceiling, sample, margin, alpha, row, share=TAIL_SHARE, permutations=PERMUTATIONS):
    """The one-sided run-permutation p-value that the tail of superci's legs is slower than Blacksmith's by more than `margin`, for the legs S and B of a plain key (a
    superci window and an earlier Blacksmith baseline). The statistic is the mean of the slowest `share` of superci's pooled legs, each divided by 1 + margin so that the
    null is "superci's tail is exactly at the margin", over the same mean of Blacksmith's legs.

    Not the p90 itself: a quantile is one order statistic and it saturates. Once a tenth of superci's runs are slow, how many more are hardly moves it, so 8 slow runs of 28
    (3x Blacksmith's slowest) had p = 0.033 on the p90 and 0.0005 on this mean, and 4 slow runs of 20 at 1.9x had 0.067 against 0.010. The mean counts every slow leg and has the
    p90's power for a slowdown of every leg (PROOF.md). Not a rank sum of each run's own p90 either: with one leg a run that is a test of the middle, blind to a tail.

    Whole runs are exchanged between the halves, each half keeping its run count and all of a run's legs: the legs of one run share its weight (a big PR is slow in every
    shard), so they are not independent draws and the runs are what chance exchanges, as in permutation_p. The p-value is (1 + the draws whose statistic is at least the
    observed) / (1 + draws); the draws stop once p > alpha is certain (a DrawnP says so); the generator is seeded from the window's run ids and `row`, so a window read
    again has the same p. 1.0 when a half has no run."""
    sv, bv = run_legs(S, ceiling, sample), run_legs(B, ceiling, sample)
    if not sv or not bv:
        return DrawnP(1.0)
    legs = [[w / (1 + margin) for w in v] for _, v in sorted(sv.items())] + [v for _, v in sorted(bv.items())]
    n, k = len(legs), len(sv)

    def stat(in_s):
        s = [w for u in in_s for w in legs[u]]
        b = [w for u in range(n) if u not in in_s for w in legs[u]]
        return upper_mean(s, share) / upper_mean(b, share)

    t_obs = stat(set(range(k)))
    rng = random.Random(int.from_bytes(hashlib.sha256(json.dumps([row, sorted(sv), sorted(bv)]).encode()).digest()[:8], "big"))
    over = done = 0
    for done in range(1, permutations + 1):
        if stat(set(rng.sample(range(n), k))) >= t_obs - 1e-9:
            over += 1
            if 1 + over > alpha * (1 + permutations):
                break
    return DrawnP((1 + over) / (1 + done), done, permutations)


def plain_tail_row(S, B, ceiling, sw, bw, noise, min_runs=CANARY_P90_RUNS, margin=TAIL_MARGIN, alpha=FALSE_ROLLBACK_RATE):
    """A plain key's `wall p90` row: superci's pooled p90 `sw` at most Blacksmith's p90 `bw` x (1 + margin), the margin of the split's tail row, and never over the job's
    `ceiling` (megpt's own limit, strict). A pass whose margin is inside the run-to-run spread `noise` is NOISE (at_most). A p90 over the margin and within the ceiling FAILs only when both
    halves have min_runs runs (a p90 of fewer is one job) and tail_margin_p says it is beyond chance at `alpha`: short of runs, or within chance, it is NOISE, which the canary never
    rolls back on. A p90 over the ceiling FAILs whatever chance says."""
    sp, bp = T.q(sw, 90), T.q(bw, 90)
    cap = None if bp is None else bp * (1 + margin)
    th = f"min(B p90 {bp:.1f} x {1 + margin:g} = {cap:.1f}, ceiling {'none' if ceiling is None else f'{ceiling:g}'})" if bp is not None else f"min(B p90 x {1 + margin:g}, ceiling)"
    row = at_most("wall p90", sp, cap if ceiling is None or cap is None else min(cap, ceiling), f"<= {th}", noise)
    if row.status != FAIL or cap is None or sp is None or (ceiling is not None and sp > ceiling):
        return row
    ns, nb = len(run_legs(S, ceiling, wall_sample)), len(run_legs(B, ceiling, wall_sample))
    if min(ns, nb) < min_runs:
        return dataclasses.replace(row, status=NOISE, note=f"{row.note}, but {ns} superci and {nb} Blacksmith runs are under {min_runs} each: too few to tell a p90 from chance")
    p = tail_margin_p(S, B, ceiling, wall_sample, margin, alpha, row.name)
    if p > alpha:
        return dataclasses.replace(row, status=NOISE, note=f"{row.note}, but not beyond chance over the {margin:.0%} margin ({p_text(p, alpha)}, {ns} and {nb} runs)")
    return dataclasses.replace(row, note=f"{row.note}; beyond chance over the {margin:.0%} margin ({p_text(p, alpha)}, {ns} and {nb} runs)")


def evaluate_job(S, B, ceiling, unexplained, min_runs=MIN_RUNS, tests=None, split=False):
    """Gate 1's rows from the superci runs S and Blacksmith's B of one job, the job's ceiling in seconds (None when it has no
    row in ci-limits.tsv), the unexplained seconds of each superci job and `tests` (Tests, or None for a job with no test-name
    source: the failures row then counts a failed job as one failure). `split`: S and B are the two halves of one window (gate job --split), so the
    failures row is Fisher's exact test of the halves, and a row whose Blacksmith half is too small to compare with (under MIN_RUNS runs for a p50,
    CANARY_P90_RUNS for a p90) is NOISE and sends nothing back: one slow Blacksmith run of three is no p90. Pure."""
    rows = []
    runs = len({o.run_id for o in S if not o.cancelled})
    rows.append(Row("n (superci runs)", str(runs), f">= {min_runs}", PASS if runs >= min_runs else FAIL, "counts runs, not shards"))
    sw, bw = wall_sample(S, ceiling), wall_sample(B, ceiling)
    sq, bq = queue_sample(S), queue_sample(B)
    if not sw or not bw:
        why = "no successful, timed-out or cancelled-after-start superci jobs" if not sw else "no Blacksmith runs in the baseline window"
        walls = ((SHARD_ROW, "per-shard superci / Blacksmith median wall"), (TAIL_ROW, "per-shard superci / Blacksmith p90 wall"),
                 (E2E_ROW, "per-shard superci / Blacksmith median queue + wall"), (E2E_TAIL_ROW, "per-shard superci / Blacksmith p90 queue + wall")) if split else (("wall p50", "<= Blacksmith p50"), ("wall p90", f"<= min(Blacksmith p90 x {1 + TAIL_MARGIN:g}, ceiling)"))
        for name, th in walls + (("queue wait p50", "<= Blacksmith p50"), ("queue wait p90", f"<= Blacksmith p90 + {QUEUE_P90_SLACK_S:g} s")):
            rows.append(Row(name, "-", th, FAIL, why))
    else:
        wall_noise = run_spread([o for o in S if o.ok], lambda o: o.wall)
        queue_noise = run_spread([o for o in S if o.queue is not None and not o.cancelled], lambda o: o.queue)
        if split:
            # Compared per shard, never pooled (SHARD_ROW). The ceiling is still the job's own: superci's p90 within it, whatever Blacksmith's was.
            rows.append(shard_wall_row(S, B, ceiling))
            rows.append(tail_row(S, B, ceiling))
            rows.append(e2e_row(S, B, ceiling))
            rows.append(e2e_tail_row(S, B, ceiling))
            if ceiling is not None:
                rows.append(at_most(CEILING_ROW, T.q(sw, 90), ceiling, f"<= ceiling {ceiling:g} s", wall_noise))
        else:
            rows.append(plain_median_row("wall p50", S, B, ceiling, wall_sample, wall_noise, sw, bw))
            rows.append(plain_tail_row(S, B, ceiling, sw, bw, wall_noise))
        rows.append(plain_median_row("queue wait p50", S, B, ceiling, lambda obs, _ceiling: queue_sample(obs), queue_noise, sq, bq))
        rows.append(at_most("queue wait p90", T.q(sq, 90), T.q(bq, 90) + QUEUE_P90_SLACK_S, f"<= B p90 {T.q(bq, 90):.1f} + {QUEUE_P90_SLACK_S:g} s", queue_noise))
        if split:
            nb = len({o.run_id for o in B if not o.cancelled})
            for i, r in enumerate(rows):
                need = CANARY_P90_RUNS if r.name.endswith("p90") else min_runs if r.name.endswith("p50") else None
                if need is not None and nb < need:
                    rows[i] = dataclasses.replace(r, status=NOISE, note=f"no Blacksmith runs enough to compare yet: the split's Blacksmith half has {nb}, under {need}")
            for i, r in enumerate(rows):
                if r.name in QUEUE_ROWS + (SHARD_ROW, TAIL_ROW):  # report-only in a split: E2E_ROW and E2E_TAIL_ROW judge the time a job waits for, queue and wall together
                    rows[i] = dataclasses.replace(r, note="; ".join(x for x in (r.note, f"report-only in a split, no rollback: {E2E_ROW} judges speed") if x))
    everything = list(S) + list(B)
    S_done, B_done = [o for o in S if not o.cancelled], [o for o in B if not o.cancelled]
    counted = [o for o in S_done if not o.ok and not excused(o, everything)]
    skipped = sum(1 for o in S_done if not o.ok) - len(counted)
    notes, detail = ([f"{skipped} more also failed on Blacksmith at the same commit"] if skipped else []), ()
    b_failed = [o for o in B_done if not o.ok]
    b_counted = b_failed
    if tests is not None:
        counted, more, detail = judge_by_tests(counted, tests)
        notes += more
        # Blacksmith's side leaves out only the red cluster superci's failures were excused by: a failed main job whose every failing test is among
        # the tests that excused a superci failure here (so a failure is not counted on both sides). Scattered Blacksmith failures on other tests, one
        # on another branch, one not read, one naming no test and one with a hard reason still count toward the allowance.
        b_counted = [o for o in b_failed if not _cluster_failure(tests.b_reads.get(o.job_id), tests.excused)]
    s_runs, b_runs = {o.run_id for o in S_done}, {o.run_id for o in B_done}
    failed_runs = collections.Counter(o.run_id for o in counted)  # run -> its counted failed legs
    b_failed_runs, b_counted_runs = {o.run_id for o in b_failed}, {o.run_id for o in b_counted}
    b_rate = len(b_counted_runs) / len(b_runs) if b_runs else 0.0
    legs_of = ", ".join(f"{r} ({c})" for r, c in failed_runs.most_common(10)) + (" ..." if len(failed_runs) > 10 else "")
    if not split:
        allowed = run_failure_allowance(len(s_runs), b_rate)
        ok = len(failed_runs) <= allowed
        threshold = f"<= {allowed} at a {100 * FALSE_ROLLBACK_RATE:g}% false-rollback bound (Blacksmith {len(b_counted_runs)}/{len(b_runs)} runs = {100 * b_rate:.1f}%)"
    elif len(b_runs) < min_runs:  # a Blacksmith half of a few runs knows no rate: the floor, as against a clean baseline
        ok = len(failed_runs) <= min(MIN_ALLOWED_FAILED_RUNS, len(s_runs))
        threshold = (f"<= {min(MIN_ALLOWED_FAILED_RUNS, len(s_runs))}: the split's Blacksmith half has {len(b_runs)} runs, under {min_runs}, so the floor "
                     f"(Blacksmith {len(b_counted_runs)}/{len(b_runs)} runs = {100 * b_rate:.1f}%)")
    else:
        pv = split_excess_p(len(failed_runs), len(s_runs), len(b_counted_runs), len(b_runs))
        ok = len(failed_runs) <= MIN_ALLOWED_FAILED_RUNS or pv > FALSE_ROLLBACK_RATE
        threshold = (f"Fisher's exact p {pv:.3g} > {FALSE_ROLLBACK_RATE:g} that superci's half fails more than Blacksmith's "
                     f"(Blacksmith {len(b_counted_runs)}/{len(b_runs)} runs = {100 * b_rate:.1f}%)")
    by_size = failures_by_size(S_done, counted, B_done, b_failed, b_counted, min_runs) if split else ()
    rows.append(Row("failures (superci)", f"{len(failed_runs)} of {len(s_runs)} ({len(counted)} legs)", threshold,
                    PASS if ok else FAIL, "; ".join(notes), tuple(detail) + (
                        (f"failed superci runs (counted legs): {legs_of}",) if failed_runs else ()) + (
                        (f"Blacksmith failure rate: {100 * len(b_failed_runs) / len(b_runs) if b_runs else 0.0:.1f}% ({len(b_failed_runs)} of {len(b_runs)} runs) before, {100 * b_rate:.1f}% ({len(b_counted_runs)} of {len(b_runs)} runs) "
                         f"after excluding {len(b_failed) - len(b_counted)} failed main job{'' if len(b_failed) - len(b_counted) == 1 else 's'} whose every failing test excused a superci failure; the bound uses the rate after",) if tests is not None else ()), sizes=by_size))
    p50u = T.q(unexplained, 50)
    rows.append(Row("unexplained p50 (timeline)", fmt_s(p50u), f"< {MAX_UNEXPLAINED_S:g} s", PASS if p50u is not None and p50u < MAX_UNEXPLAINED_S else FAIL,
                    "" if unexplained else "no superci timelines"))
    if split:
        rows.append(ramp_row(S, rows))
    return rows


def _cluster_failure(read, excused):
    """Whether a Blacksmith main job's failure is only tests that excused a superci failure: read, test-level names only, no hard reason."""
    return bool(read and read.tests and not read.coarse and not read.hard and read.tests <= excused)


def set_alarm(alarm, superci_set):
    """The per-set alarm of a set: superci-pull-oldest-job-wait for superci-4cpu is superci-pull-oldest-job-wait-4cpu."""
    return f"{alarm}-{superci_set.removeprefix('superci-')}"


def watched(alarms, sets):
    """[(set, alarm, per_set)] the canary watches for `sets`, one entry per set and wait or stall alarm. A set's own alarm is
    watched when `alarms` (alarm_states' answer) has it; one it does not have (alarms.sh not yet run, StalledSets not yet published,
    a split set such as superci-4cpu-2 that alarms.sh makes none for) falls back to the listener-wide alarm, and so does a job with
    no set known (set None): the gate is never blind, only less partitioned where it cannot be."""
    return [(s, own if s and own in alarms else base, bool(s and own in alarms))
            for s in sorted(set(sets)) or [None] for base in SET_ROLLBACK_ALARMS for own in [set_alarm(base, s) if s else base]]


def rollback_alarms(alarms, sets):
    """The alarms a canary that ran on `sets` rolls back on: the global ROLLBACK_ALARMS and each set's watched alarms."""
    return list(dict.fromkeys(list(ROLLBACK_ALARMS) + [a for _, a, _ in watched(alarms, sets)]))


def judged_on(alarms, sets):
    """One line saying which alarm each set is judged on, e.g.
    `superci-4cpu by superci-pull-oldest-job-wait-4cpu, superci-pull-jobs-stalled-4cpu; superci-4cpu-2 by superci-pull-oldest-job-wait (no per-set alarm), ...`."""
    by = {}
    for s, a, own in watched(alarms, sets):
        by.setdefault(s or "no set known", []).append(a if own else f"{a} (no per-set alarm)")
    return "; ".join(f"{s} by {', '.join(a)}" for s, a in by.items())


def canary_verdict(rows, alarms, sets=()):
    """The reasons a live canary must go back to Blacksmith, from gate 1's rows, the alarm states and `sets`, the superci sets the
    job ran on (job_sets); empty keeps it. A p50 row counts once n passes and a p90 row once there are CANARY_P90_RUNS runs, each
    only as FAIL (NOISE asks for runs, not a rollback), and never when Blacksmith had no runs to compare with; the failures row
    counts from the first run. Of the alarms only rollback_alarms(alarms, sets) count: each is a superci job not served, and the
    job's sets alone are the ones that serve it, bar the two that stop every set. A set with no alarm of its own in `alarms`, and
    a job with no set, are judged on the listener-wide wait and stall alarms (watched)."""
    by = {r.name: r for r in rows}
    n = by.get("n (superci runs)")
    runs = int(n.value) if n and n.value.isdigit() else 0
    need = {"wall p50": MIN_RUNS, "queue wait p50": MIN_RUNS, SHARD_ROW: MIN_SHARD_RUNS, TAIL_ROW: MIN_SHARD_RUNS, E2E_ROW: MIN_SHARD_RUNS, E2E_TAIL_ROW: MIN_SHARD_RUNS, "wall p90": CANARY_P90_RUNS, CEILING_ROW: CANARY_P90_RUNS, "queue wait p90": CANARY_P90_RUNS,
            "failures (superci)": 0}
    split = E2E_ROW in by  # a split's queue wait and per-shard wall are report-only: its time to finish is judged end to end
    harmed = [r for r in (by.get(k) for k in ROLLBACK_ROWS if not (split and k in QUEUE_ROWS)) if r and r.status == FAIL and runs >= need[r.name] and not r.note.startswith("no Blacksmith runs")]
    return ([f"{r.name}: {r.value} vs {r.threshold}" for r in harmed]
            + [f"{a} in ALARM" for a in rollback_alarms(alarms, sets) if alarms.get(a) == "ALARM"])


def job_sets(S_jobs, B_jobs):
    """The superci sets a job runs on, for the canary's alarms: the `set` of each of its superci records or, for a job read from
    GitHub, the superci label of its runner. A job with no superci run yet is judged on the sets of the label it ran under on
    Blacksmith (blacksmith-4vcpu-ubuntu-2404 is superci-4cpu), read with Blacksmith's listing and no further call; one with
    neither has no set, and only the alarms that stop every set can send it back."""
    ran = {j.get("set") or superci_label(j.get("labels")) for j in S_jobs} - {None}
    return sorted(ran or {superci_label(j.get("labels")) for j in B_jobs} - {None})


QUEUE_BRANCH = "trunk-merge/"  # the head_branch of a Trunk merge-queue copy: in draft-PR mode a pull_request run of this branch


def like_for_like(S_jobs, B_jobs, listed):
    """(S_jobs, B_jobs, (superci's run ids left out, Blacksmith's)): both halves of a key with its merge-queue runs (a run of `trunk-merge/*`, Trunk's draft-PR copy)
    taken out, so the halves are compared on the same kind of runs, PR and main runs only, whatever the row. A queue copy runs against the whole queue's load and is
    slower than a PR's run, so a half with them against a half without would flatter superci; and while megpt-mono sends queue runs to Blacksmith alone, a 24 h window
    still holds the few superci ran before it did, so the rule cannot wait for superci's half to hold none. A run's branch is its listing's `head_branch` (RUN_FIELDS,
    already in the shared listing: no GitHub read), matched as GitHub's startsWith is, in any case, and joined to a job by its run id, since a superci job's record
    carries a pull request's merge ref and not its head branch. A run the listing lacks (one still running) is not a queue run. A window with no queue run is unchanged."""
    queue = {r["id"] for r in listed if (r.get("head_branch") or "").lower().startswith(QUEUE_BRANCH)}
    if not queue:
        return S_jobs, B_jobs, (set(), set())
    out = tuple({j["run_id"] for j in half if j.get("run_id") in queue} for half in (S_jobs, B_jobs))
    return [j for j in S_jobs if j.get("run_id") not in queue], [j for j in B_jobs if j.get("run_id") not in queue], out


def parse_limits(text):
    """{(workflow, job): seconds} from ci-limits.tsv."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            try:
                out[(parts[0], parts[1])] = float(parts[2])
            except ValueError:
                pass
    return out


def matches(job_name, wanted):
    """The job itself, or one of its matrix legs (`name (leg)`)."""
    return job_name == wanted or job_name.startswith(wanted + " (")


# ---------------------------------------------------------------------------------------------------------------------
# Failing tests and window floors: a test red on Blacksmith's main too is not superci's regression.
# ---------------------------------------------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Floor:
    """The earliest a parity window of a job may start: a megpt-mono commit and its committer time on main."""
    commit: str
    at: str
    why: str


# job name -> Floor. A window that starts before it is clamped to it (both superci's --since and Blacksmith's baseline start), and a
# Blacksmith window that ends before it is refused: runs from before the floor ran under a cost neither runner owns, so they are no parity sample.
WINDOW_FLOORS = {
    "integration": Floor("4e75d940d01c2ec79ef887558b1d050ed2eef4e5", "2026-11-27T20:33:52Z",
                         "megpt-mono #36944 ended the 5-25 minute resets between integration targets"),
    "unit-tests": Floor("bdfa0fed349ceecee9b2cd1522a0cc5f442a9d9f", "2026-11-28T05:52:41Z",
                        "megpt-mono #36789, the last of ci-speed's Nov 28 flake fixes (with #36883 0c49174 and #36887 df260e4)"),
}


def clamp_window(job, since, b_lo, b_hi, floors=None, split=False):
    """(since, b_lo, lines): the parity window of `job` held to its floor, and a line for each clamp. A Blacksmith window that ends at
    or before the floor holds nothing of the job after it, so it is refused (SystemExit), never read as empty. A split's one window
    is passed as both (b_lo = since): only --since is reported."""
    f = (WINDOW_FLOORS if floors is None else floors).get(job)
    if f is None:
        return since, b_lo, []
    at, name = T.ts(f.at), f"window floor ({job}): {f.commit[:7]} at {f.at}, {f.why}"
    if b_hi <= at:
        raise SystemExit(f"refusing: Blacksmith's window for {job} ends at {T.iso(b_hi)}, before {name}: no run in it is a parity sample")
    lines = [f"{what} {T.iso(t)} clamped to {f.at}" for what, t in (("--since", since), ("Blacksmith baseline start", b_lo))[:1 if split else 2] if t < at]
    return max(since, at), max(b_lo, at), [f"{name}; " + "; ".join(lines)] if lines else [f"{name}; the window starts after it, nothing clamped"]


PARSER_VERSION = 3  # bump with a parser change or a change to what a read stores: the cache keeps what was read by job and version
MAX_TEST_READS = 150
_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[@-Z\\-_]")  # CSI (colours, cursor), OSC (titles, links), charset and two-byte escapes
_FAIL = re.compile(r"^\s*\(fail\) (.*?)(?: \[[\d.]+ ?m?s\])?$")
_SUMMARY = re.compile(r"^\s*(\d+) (?:fail|errors?)$")  # bun's ` 1 fail` and ` 2 errors` lines, one of each at the end of a file's run
_UNHANDLED = re.compile(r"^# Unhandled error between tests")
_CUT = re.compile(r"(The operation was canceled|has exceeded the maximum execution time|received a shutdown signal|lost communication with the server)")
_RAN = re.compile(r"^Ran \d+ tests? across ")  # bun's last line of a run that finished
_PROCESS_EXIT = re.compile(r"##\[error\]Process completed with exit code (\d+)")  # GitHub's own line when a step's command ends non-zero; a test's output that says the same is not it
BUN_FAILED_EXIT = 1  # bun test's exit code when tests failed; any other code of a file or target is a crash, a kill or a harness failure


def log_lines(text):
    """The lines of a job log without GitHub's timestamps and bun's colours."""
    return [_ANSI.sub("", _STAMP.sub("", raw, count=1)).rstrip() for raw in text.splitlines()]


@dataclasses.dataclass(frozen=True)
class Parsed:
    """What a log says failed. tests: test-level names (`<file> :: <suite > test>`). coarse: files or targets that failed with no `(fail)`
    line to name a test. hard: reasons the job failed in a way its named tests do not explain (a file stopped at its time limit or killed,
    a shard cut short, a runner crash, an error between tests, bun counting more failures than the log names): such a job counts."""
    tests: frozenset = frozenset()
    coarse: frozenset = frozenset()
    hard: tuple = ()


class _Run:
    """One file's (or target's) bun run as the log shows it: its `(fail)` names, the failures and errors bun's summary counts."""

    def __init__(self):
        self.fails, self.reported, self.unhandled, self.ran, self.exit = [], 0, False, False, None


class _Runs:
    """The runs of a log in the order it shows them, one per header: a file or target that runs twice has two, each with its own `ran` and
    `exit`. Lines of bun's output belong to the current run; the runner's verdict on a name (`exited N`) belongs to the latest run of it."""

    def __init__(self):
        self.items, self.cur = [], None

    def start(self, name):
        self.cur = _Run()
        self.items.append((name, self.cur))

    def end(self):
        self.cur = None

    def here(self):
        if self.cur is None:
            self.start(None)
        return self.cur

    def latest(self, name):
        for n, r in reversed(self.items):
            if n == name:
                return r
        self.items.append((name, _Run()))
        return self.items[-1][1]


def _runs_parsed(runs, coarse, hard):
    """(tests, coarse, hard) from the runs: each `(fail)` name, a summary that counts more than the log names, an error between tests, a run
    that died after its failures. A job is hard when any one of its runs is."""
    tests = set()
    for name, r in runs.items:
        tests |= {f"{name} :: {f}" if name else f for f in r.fails}
        if r.reported > len(r.fails):
            hard.append(f"{name or 'a test file'}: bun's summary counts {r.reported} failures and errors, the log names {len(r.fails)} tests")
        if r.unhandled:
            hard.append(f"{name or 'a test file'}: an error between tests")
        if r.fails and r.exit not in (None, 0) and not r.ran:
            hard.append(f"{name or 'a test file'} exited {r.exit} with no bun summary: the run died after its failures")
    return frozenset(tests), frozenset(coarse), tuple(dict.fromkeys(hard))


def _exit_of(runs, coarse, hard, name, code):
    """A file or target that exited non-zero: coarse when no test is named for it, hard when the code is not bun's failed-tests code."""
    runs.latest(name).exit = int(code)
    if int(code) != BUN_FAILED_EXIT:
        hard.append(f"{name} exited {code}, not bun's {BUN_FAILED_EXIT} for failed tests")
    if not runs.latest(name).fails:
        coarse.add(name)


def _runner_line(line, hard):
    """GitHub's `Process completed with exit code N` for a step: any N other than bun's 1 is a kill or a crash (137 is the OOM killer). Whether it
    was one is decided here; True when the line was one."""
    m = _PROCESS_EXIT.match(line)
    if m and int(m.group(1)) != BUN_FAILED_EXIT:
        hard.append(f"the step's process exited {m.group(1)}")
    return bool(m)


def parse_unit_log(text):
    """The failures of a unit-tests job from its log. scripts/verify/test-files.ts runs one `bun test` per file and replays its output
    under `== bun test --isolate <file>`; bun prints `(fail) <suite > test> [<ms>]` per failed test and a summary of ` N fail` and
    ` N error`. Its own lines name a file that did not finish: `test-files: <file> was stopped at <limit>` and
    `terminated by <signal>` are hard, `exited N` is coarse (no test named) and hard when N is not bun's 1. A job cut by timeout-minutes
    or a cancel shows GitHub's own line, which is hard too."""
    runs, coarse, hard = _Runs(), set(), []
    for line in log_lines(text):
        if m := re.match(r"== bun test --isolate (.+)$", line):
            runs.start(m.group(1))
        elif m := _FAIL.match(line):
            runs.here().fails.append(m.group(1))
        elif m := _SUMMARY.match(line):
            runs.here().reported += int(m.group(1))
        elif _RAN.match(line):
            runs.here().ran = True
        elif _UNHANDLED.match(line):
            runs.here().unhandled = True
        elif m := re.match(r"test-files: (.+?) exited (\d+)$", line):
            _exit_of(runs, coarse, hard, m.group(1), m.group(2))
        elif m := re.match(r"test-files: (.+?) was stopped at (.*)$", line):
            coarse.add(m.group(1))
            hard.append(f"{m.group(1)} was stopped at {m.group(2)}")
        elif m := re.match(r"test-files: (.+?) terminated by (\S+); stopping$", line):
            coarse.add(m.group(1))
            hard.append(f"{m.group(1)} was terminated by {m.group(2)}")
        elif _runner_line(line, hard):
            pass
        elif _CUT.search(line):
            hard.append(f"the job was cut short ({line.strip()[:120]})")
    return Parsed(*_runs_parsed(runs, coarse, hard))


def parse_integration_log(text):
    """The failures of an integration shard from its log. testRunner.ts prints each target's output between
    `[integration] ── target N/M (...): <target>` and `── end target`. A target that failed with no `(fail)` line in it is coarse, and hard when
    its exit code is not bun's 1; one killed by its watchdog, one left unfinished when the shard was cut short, and a crashed runner
    (`Integration runner crashed`) are hard."""
    runs, coarse, hard, listing = _Runs(), set(), [], False
    for line in log_lines(text):
        if listing and (m := re.match(r" - (.+?)(?: \(exit code (\d+)\))?$", line)):
            if listing == "cut":
                coarse.add(m.group(1))
                hard.append(f"{m.group(1)} did not finish: the shard was cut short")
            elif m.group(2):
                _exit_of(runs, coarse, hard, m.group(1), m.group(2))
            continue
        listing = False
        if m := re.match(r"\[integration\] ── target \S+ \(.*\): (.+)$", line):
            runs.start(m.group(1))
        elif line.startswith("[integration] ── end target"):
            runs.end()
        elif m := _FAIL.match(line):
            runs.here().fails.append(m.group(1))
        elif m := _SUMMARY.match(line):
            runs.here().reported += int(m.group(1))
        elif _RAN.match(line):
            runs.here().ran = True
        elif _UNHANDLED.match(line):
            runs.here().unhandled = True
        elif m := re.match(r"\[integration\] Target failed with exit code (\d+): (.+)$", line):
            _exit_of(runs, coarse, hard, m.group(2), m.group(1))
        elif m := re.match(r"\[integration\] Target hung past its watchdog and was killed: (.+)$", line):
            coarse.add(m.group(1))
            hard.append(f"{m.group(1)} hung past its watchdog and was killed")
        elif re.match(r"\[integration\] \d+ of \d+ target\(s\) did not finish before \w+:$", line):
            listing = "cut"
        elif re.match(r"\[integration\] \d+ integration target\(s\) failed:$", line):
            listing = "failed"
        elif m := re.match(r"\[integration\] Integration runner crashed: (.*)$", line):
            hard.append(f"the integration runner crashed: {m.group(1)[:120]}")
        elif _runner_line(line, hard):
            pass
        elif _CUT.search(line):
            hard.append(f"the job was cut short ({line.strip()[:120]})")
    return Parsed(*_runs_parsed(runs, coarse, hard))


@dataclasses.dataclass(frozen=True)
class NameSource:
    """Where a job's failing test names come from: the step that runs the tests and the parser of its log."""
    step: str
    parse: object
    what: str


# job name -> NameSource. A job with no entry keeps the job-level rule. Both jobs print their failures in the job log, which the App's
# Actions: read permission already covers (the timeline reads logs on it): one call per failed job. check-run annotations would be
# smaller but need Checks: read, which the App is not documented to hold; unit-tests has no annotation naming a test either.
NAME_SOURCES = {
    "unit-tests": NameSource("Run tests", parse_unit_log, "bun's `(fail)` lines under each `== bun test` header of the job log"),
    "integration": NameSource("Run integration tests", parse_integration_log, "bun's `(fail)` lines and the target lines of the job log"),
}


@dataclasses.dataclass(frozen=True)
class Read:
    """The failures of one failed job. names (tests and coarse) empty means none was named: `outside` when the job failed in a step
    other than the tests' (so it names no test and says which step), else `why` it could not be read. tests, coarse and hard are Parsed's,
    hard also holding a cancelled step or a failed step other than the tests'."""
    tests: frozenset = frozenset()
    why: str = ""
    outside: bool = False
    coarse: frozenset = frozenset()
    hard: tuple = ()

    @property
    def names(self):
        return self.tests | self.coarse


@dataclasses.dataclass
class Tests:
    """Everything the failures row reads about test names. reads: Obs.job_id -> Read, for each superci failure the job-level rule would
    count. red: test name -> the Blacksmith main runs it failed in. main_runs/main_failed: Blacksmith main runs of the window that ended
    red and the failed jobs read in them. main_unread: (run id, why) of a failed Blacksmith main job whose log could not be read.
    red_jobs: test name -> how many failed Blacksmith main jobs it failed in. b_reads: Blacksmith job id -> Read, for each failed main job
    read. excused: the tests that excused a superci failure (set by judge_by_tests); the Blacksmith failure rate leaves out a main job
    only when every test it failed is among them."""
    source: str
    reads: dict
    red: dict
    main_runs: int = 0
    main_failed: int = 0
    main_unread: list = dataclasses.field(default_factory=list)
    logs: int = 0
    red_jobs: dict = dataclasses.field(default_factory=dict)
    b_reads: dict = dataclasses.field(default_factory=dict)
    excused: frozenset = frozenset()


class OverBudget(Exception):
    pass


def step_reasons(steps, test_step):
    """Why a job's steps say it failed in more than a red test: a cancelled step (timeout-minutes or a cancel cut it), a step with no
    conclusion on a finished job (its runner was lost) or a failed step other than the tests'."""
    out = []
    for s in steps:
        if s.get("conclusion") is None:
            out.append(f"step '{s.get('name')}' has no conclusion on a finished job: the runner was lost")
        elif s.get("conclusion") == "cancelled":
            out.append(f"step '{s.get('name')}' was cancelled: the job was cut short")
        elif s.get("conclusion") == "failure" and s.get("name") != test_step:
            out.append(f"step '{s.get('name')}' failed")
    return tuple(out)


class NameReader:
    """What a failed job's log says failed, one log call each, kept in the cache like the run listings (only a finished job is read, so
    only a finished job is kept). A job whose steps are known and whose test step succeeded names no test and costs no call."""

    def __init__(self, gh, cache, source, limit=MAX_TEST_READS):
        self.gh, self.cache, self.source, self.limit, self.logs = gh, cache, source, limit, 0

    def read(self, job):
        steps = job.get("steps") or []
        tested = next((s for s in steps if s.get("name") == self.source.step), None)
        if tested is not None and tested.get("conclusion") in ("success", "skipped"):
            bad = next((s.get("name") for s in steps if s.get("conclusion") in ("failure", "cancelled")), None)
            return Read(frozenset(), f"failed outside the '{self.source.step}' step" + (f", in '{bad}'" if bad else ""), outside=True)
        if not job.get("completed_at"):
            return Read(why="the job had not finished")

        def fetch():
            if self.logs >= self.limit:
                raise OverBudget
            self.logs += 1
            p = self.source.parse(self.gh.api(f"actions/jobs/{job['id']}/logs", keep=False, raw=True))
            return {"tests": sorted(p.tests), "coarse": sorted(p.coarse), "hard": list(p.hard),
                    "why": "" if p.tests or p.coarse or p.hard else f"the log of {job.get('name')} names no failing test"}

        try:
            got = self.cache.get(f"tests:v{PARSER_VERSION}:{self.gh.repo}:{job['id']}", fetch)
        except OverBudget:
            return Read(why=f"not read: the {self.limit} log reads of --max-test-reads are used up")
        except UnicodeDecodeError as e:
            return Read(why=f"log not read (it is not valid UTF-8: {str(e)[:100]})")
        except BudgetFloor:
            raise
        except SystemExit as e:
            if "budget is used up" in str(e) or "rate limit" in str(e).lower():
                raise SystemExit(f"stopping: {e}")
            return Read(why=f"log not read ({str(e)[:160]})")
        return Read(frozenset(got["tests"]), got["why"], coarse=frozenset(got["coarse"]), hard=tuple(got["hard"]) + step_reasons(steps, self.source.step))


def census_leg(name):
    """A leg of integration's V3 census (`integration (3, v3)`), which runs every shard under another owner policy: not an ordinary run."""
    return bool(re.search(r", v3\)$", name))


def main_red_runs(listed, job_window):
    """The Blacksmith main runs of the window that ended red, from the run listing the gate already holds (no call). A run started by
    hand (workflow_dispatch: a census, a hoist record) is not an ordinary push or schedule, so it is left out."""
    lo, hi = job_window
    return [r for r in listed if r.get("head_branch") == "main" and r.get("event") != "workflow_dispatch" and lo <= (T.ts(r.get("created_at")) or 0) <= hi
            and r.get("conclusion") in ("failure", "timed_out", "cancelled")]


def gather_tests(gh, cache, source, name, candidates, s_jobs, events, listed, window, limit=MAX_TEST_READS, only_runs=None):
    """Tests for the failures row. `candidates` are the superci failures the job-level rule would count, `s_jobs` the REST-shaped jobs
    of S by id. Superci's side comes first in the read budget. A record has no GitHub job id, so each failed record is matched to its
    REST job in its run's listing (one call a run, cached, as with_github_created does), which also gives the job's steps.
    Blacksmith's side is every failed `name` job of the ordinary main runs listed in `window` that ended red (not only the sample the
    rates are drawn from; no census leg, no manual run), read once and then cached. Only test-level names are red: a file or target
    named for failing with no test is not. `only_runs` (a split's Blacksmith half: its run ids) keeps the main runs read to those."""
    src, reader, reads = NAME_SOURCES[name], NameReader(gh, cache, NAME_SOURCES[name], limit), {}
    listing = jobs_of(gh, [{"id": r} for r in sorted({s_jobs[o.job_id]["run_id"] for o in candidates})], attempts="all") if events and candidates else {}
    for o in candidates:
        j = s_jobs[o.job_id]
        if events:
            j = rest_job_of({"name": j.get("name"), "runner": j.get("runner_name"), "finish_time": j.get("completed_at")}, listing.get(j["run_id"], []))
            if j is None:
                reads[o.job_id] = Read(why="no job of its run in GitHub's listing matches the record (name, runner, finish), so its log cannot be found")
                continue
        reads[o.job_id] = reader.read(j)
    runs = main_red_runs(listed, window)
    if only_runs is not None:
        runs = [r for r in runs if r["id"] in only_runs]
    by_run = jobs_of(gh, runs, attempts="all") if runs else {}
    t = Tests(source, reads, {}, main_runs=len(runs))
    red, red_jobs = collections.defaultdict(set), collections.Counter()
    for r in runs:
        for j in by_run.get(r["id"], []):
            if (not matches(j.get("name") or "", name) or census_leg(j.get("name") or "") or j.get("conclusion") not in ("failure", "timed_out")
                    or fleet_or_label(j) != "blacksmith"):
                continue
            t.main_failed += 1
            got = t.b_reads[j["id"]] = reader.read(j)
            for n in got.tests:
                red[n].add(r["id"])
                red_jobs[n] += 1
            if not got.names and not got.outside:
                t.main_unread.append((r["id"], got.why or "; ".join(got.hard) or "no reason given"))
    t.red, t.red_jobs, t.logs = {n: sorted(ids) for n, ids in red.items()}, dict(red_jobs), reader.logs
    return t


def judge_by_tests(counted, tests, show=20):
    """(counted, notes, detail): the superci failures the job-level rule counted, less those excused, and the lines that say what was
    excluded and why each other failure counted. A failure is excused only when it is explained by test-level names alone, each red on
    Blacksmith's main in the window: it counts when a failing test is in no failed Blacksmith main job of the window, when its job timed out,
    when it has a reason beyond its named tests (a file stopped or killed, a shard cut short, a runner crash, an error between tests, a
    summary counting more failures than the log names, a cancelled or failed non-test step), when it is named by a file or target alone,
    and when its tests cannot be read (fail closed). Nothing is dropped without a line. Sets tests.excused."""
    kept, gone, fresh = [], [], {}
    unread, outside, beyond, coarse = (collections.defaultdict(list) for _ in range(4))
    for o in counted:
        r = tests.reads.get(o.job_id) or Read(why="no read was made")
        if o.timed_out:
            kept.append(o)
            beyond["the job timed out"].append(o.run_id)
            continue
        if r.hard:
            kept.append(o)
            for why in r.hard:
                beyond[why].append(o.run_id)
            continue
        if not r.names:
            kept.append(o)
            (outside if r.outside else unread)[r.why].append(o.run_id)
            continue
        if r.coarse:
            kept.append(o)
            coarse[f"named only by its file or target ({', '.join(sorted(r.coarse))[:160]}): no test-level name to compare"].append(o.run_id)
            continue
        new = sorted(n for n in r.tests if n not in tests.red)
        if new:
            kept.append(o)
            fresh.setdefault(o.run_id, set()).update(new)
        else:
            gone.append(o)
    detail, notes = [], []
    tests.excused = frozenset(n for o in gone for n in tests.reads[o.job_id].tests)
    if gone:
        names = sorted(tests.excused)
        runs = sorted({o.run_id for o in gone})
        red_runs = sorted({i for n in names for i in tests.red[n]})
        once = " (1 Blacksmith failure: flaky?)"  # an exclusion that rests on one failure of the test on main
        detail.append(f"excluded (red on Blacksmith main too): {', '.join(n + (once if tests.red_jobs.get(n) == 1 else '') for n in names)} in {', '.join(map(str, runs))}")
        detail.append(f"  red on Blacksmith main in runs {', '.join(map(str, red_runs))}")
        notes.append(f"{len(gone)} more failed only on tests red on Blacksmith main too (excluded, listed below)")
    if fresh:
        names = sorted({n for ns in fresh.values() for n in ns})
        detail.append(f"counted, green on Blacksmith main: {', '.join(names[:show])}" + (f" and {len(names) - show} more" if len(names) > show else "") + f" in {', '.join(map(str, sorted(fresh)))}")
    for label, group in (("failed beyond its named tests (fail closed)", beyond), ("named by file or target only (fail closed)", coarse),
                         ("failing tests unreadable (fail closed)", unread), ("no test failed", outside)):
        for why, runs in sorted(group.items()):
            detail.append(f"counted, {label}: run {', '.join(map(str, sorted(set(runs))))}: {why}")
    if tests.main_unread:
        detail.append(f"Blacksmith main: {len(tests.main_unread)} of {tests.main_failed} failed jobs could not be read ({tests.main_unread[0][1]}); no exclusion is drawn from them")
    return kept, notes, detail


# ---------------------------------------------------------------------------------------------------------------------
# The listener's job records: what superci's side of every comparison is read from, with no GitHub call (but for a dispatched job's created_at).
# ---------------------------------------------------------------------------------------------------------------------

RECORDS_WHERE = 'msg = "tl" and ev = "job.record"'
TIMEOUT_SLACK_S = 5.0  # a failed job that ran to within this of the job's ceiling timed out
EVENTS_BASELINE_RUNS = 100  # Blacksmith's side still comes from GitHub: a spread sample of this many runs, cached, since a finished job never changes


def job_records(profile, lo, hi):
    """The listener's job.record events written in [lo, hi], one per job: GitHub redelivers a completion until the listener
    acknowledges it, so a job can have two lines and the first is kept. A partial record (a completion after a listener restart, its start unknown) is left out, but a job cancelled before any runner took it (partial, cancelled, no runner) is kept: it is a queue-wait lower bound, which a slow plane must not hide."""
    seen, out = set(), []
    for e in T.listener_events(profile, lo, hi, where=RECORDS_WHERE):
        if e.get("partial") and not (e.get("conclusion") == "cancelled" and not e.get("runner")):
            continue  # a completion after a listener restart: its start is unknown, so it has no queue wait or wall time to count.
            #           A job cancelled before any runner took it has no start either, and is kept: its queue wait is a lower bound
        if e.get("job") and e["job"] not in seen:
            seen.add(e["job"])
            out.append(e)
    return out


def first_record(profile, now):
    """When the listener wrote its first job.record in the last 30 days (epoch seconds), or None when it wrote none."""
    rows = T.insights(profile, CW_REGION, T.LISTENER_GROUP, f'filter {RECORDS_WHERE} | stats min(t_ms) as first', now - 30 * 86400, now)
    return int(rows[0]["first"]) / 1000 if rows and rows[0].get("first") else None


def resolve_source(a, since, now):
    """The source superci's jobs are read from. `auto` (the default) reads the listener's records when the window starts after the first
    one and GitHub otherwise, so a window from before the records is never read as empty. Said on the first line of the output."""
    if a.superci_source != "auto":
        return a.superci_source
    first = first_record(a.profile, now)
    return "events" if first is not None and since >= first + 60 else "github"


def record_branch(e):
    """The branch (or other ref) of a record's workflow_ref, `owner/repo/.github/workflows/<file>@refs/heads/<branch>`. A pull
    request's ref is refs/pull/<n>/merge: the message names no head branch, so such a record matches only a glob that fits it."""
    return (e.get("workflow_ref") or "").partition("@")[2].removeprefix("refs/heads/")


def record_workflow(e):
    return os.path.basename((e.get("workflow_ref") or "").partition("@")[0])


def synth_job(e, group=T.SUPERCI_RUNNER_GROUP):
    """A record as the REST job the rest of the gate reads, so one code path decides every row. A job no runner took has no runner
    and no started_at, which is how a job cancelled in the queue is told from one cancelled while running; its label (the set's
    name when the message carried none) places it on superci. A record has no steps."""
    started = bool(e.get("wall_ms")) and e.get("start_time")
    return {"id": int(hashlib.sha1(e["job"].encode()).hexdigest()[:12], 16), "run_id": e.get("run") or 0, "name": e.get("name") or "",
            "head_branch": record_branch(e), "created_at": e.get("queue_time") or e.get("start_time") or e.get("finish_time"),
            "started_at": e["start_time"] if started else None, "completed_at": e.get("finish_time"), "conclusion": e.get("conclusion"),
            "run_attempt": 1, "runner_name": e.get("runner") if started else None,
            "runner_group_name": group if started else None, "labels": list(e.get("labels") or []) or [e.get("set") or ""], "set": e.get("set"), "steps": [],
            "wall_ms": e.get("wall_ms")}


def timeline_job(j):
    """The job as `timeline` accounts it: up to the moment its runner took it. A record has no steps to explain the job's own
    run, which the gate's unexplained row is not about (the row is the plane's time). A dispatched job's timeline starts where
    the dispatcher saw it: the wait before that, for a free identity, is the queue wait rows' and the starvation alarm's."""
    return dict(j, completed_at=j["started_at"], created_at=j.get("arrived_at") or j["created_at"])


MATCH_S = 120.0  # a record's finish and GitHub's completed_at of the same job are seconds apart; another attempt's are not


def rest_job_of(e, jobs, rename=None):
    """The REST job a dispatched record is, among the jobs of its run (every attempt): the one of its name that its identity
    ran and that completed nearest its finish, within MATCH_S. None when no job fits, or when a record with no finish fits two."""
    named = (lambda g: rename(g.get("run_id") or e.get("run"), g.get("name") or "")) if rename else (lambda g: g.get("name"))  # a key's legs by the names its shards know
    mine = [g for g in jobs if named(g) == (e.get("name") or "") and g.get("created_at") and (not e.get("runner") or g.get("runner_name") == e["runner"])]
    done = T.ts(e.get("finish_time"))
    if done is None:
        return mine[0] if len(mine) == 1 else None
    near = [g for g in mine if g.get("completed_at") and abs(T.ts(g["completed_at"]) - done) <= MATCH_S]
    return min(near, key=lambda g: abs(T.ts(g["completed_at"]) - done)) if near else None


def with_github_created(gh, recs, group=T.SUPERCI_RUNNER_GROUP, rename=None):
    """(jobs, dispatched, unmatched): synth_job of each record, a dispatched record's created_at being GitHub's own.

    A dispatched job waits for a free identity at GitHub, before its identity's shim brings it to the dispatcher, and the
    record's queue_time is when the shim did. A size short of identities would read as fast, so the wait is measured from the
    REST job's created_at, found by one jobs listing per run (all attempts, cached: a finished run never changes). A rerun
    attempt keeps its first attempt's created_at, so it counts for failures and wall time and not for queue wait, as on GitHub's
    path. `unmatched` are the dispatched records no REST job was found for: they keep the shim's arrival, a lower bound, and a
    row fails on them."""
    runs = sorted({e["run"] for e in recs if e.get("dispatch") and e.get("run")})
    listed = jobs_of(gh, [{"id": r} for r in runs], attempts="all") if runs else {}
    found = lambda e: rest_job_of(e, listed.get(e.get("run"), []), rename)
    # A cached listing can be older than the job: read while its run was in flight, or before a rerun's attempt began. A record it
    # does not match has its run listed again, once and uncached, which also replaces the entry.
    stale = sorted({e["run"] for e in recs if e.get("dispatch") and e.get("run") and found(e) is None})
    if stale:
        again = jobs_of(gh, [{"id": r} for r in stale], attempts="all", fresh=True)
        listed.update({r: again[r] or listed.get(r, []) for r in stale})
    jobs, dispatched, unmatched = [], 0, []
    for e in recs:
        j = synth_job(e, group)
        if e.get("dispatch"):
            dispatched += 1
            g = found(e)
            if g is None:
                unmatched.append(e)
            else:
                j = dict(j, created_at=g["created_at"], arrived_at=j["created_at"], run_attempt=g.get("run_attempt") or 1)
        jobs.append(j)
    return jobs, dispatched, unmatched


def with_record_walls(jobs, recs):
    """`jobs` (REST jobs of superci's runner group) with the listener's `wall_ms` set on each one a record is of: the record of the same run, name and
    runner that finished nearest the job's completed_at, within MATCH_S. A jobs listing reads a dispatched job as started when its identity accepted it,
    so its started to completed holds the wait for a machine, which the record's wall does not. A job no record matches keeps GitHub's wall. The record's
    `start_time` is set as `record_start`, where the machine began the job: is_obs ends the queue wait there, so queue + wall of a GitHub read holds the wait for a
    machine once, in the queue, as a read of the records does. When the window has records, a job none of them matches is marked `no_record`: is_obs reads
    one GitHub cancelled as cancelled in the queue, since no machine began it."""
    by = collections.defaultdict(list)
    for e in recs:
        if e.get("wall_ms") and e.get("finish_time"):
            by[(e.get("run"), e.get("name") or "", e.get("runner") or "")].append(e)
    out = []
    for j in jobs:
        near = [e for e in by.get((j.get("run_id"), j.get("name") or "", j.get("runner_name") or ""), []) if j.get("completed_at") and abs(T.ts(e["finish_time"]) - T.ts(j["completed_at"])) <= MATCH_S]
        if not near:
            out.append(dict(j, no_record=True) if recs else j)
            continue
        e = min(near, key=lambda e: abs(T.ts(e["finish_time"]) - T.ts(j["completed_at"])))
        out.append(dict(j, wall_ms=e["wall_ms"], **({"record_start": e["start_time"]} if e.get("start_time") else {})))
    return out


def dispatched_row(dispatched, unmatched):
    """A row that fails when a dispatched record's wait could not be measured from GitHub's created_at: it would read from the
    shim's arrival and hide the wait for an identity. No row when no record was dispatched."""
    if not dispatched:
        return []
    miss = len(unmatched)
    return [Row("dispatched wait from GitHub", f"{dispatched - miss} of {dispatched}", "all read from GitHub's created_at", PASS if not miss else FAIL,
                "" if not miss else f"no REST job found for {[e.get('job') for e in unmatched[:3]]}: their wait reads from the shim's arrival, a lower bound that hides a wait for an identity")]


# ---------------------------------------------------------------------------------------------------------------------
# Gate 2: scale of the plane over a replay window.
# ---------------------------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Scale:
    """Everything gate 2 reads, already fetched. None for a source that gave nothing."""
    replayed: int
    completed: int
    stranded: list            # (job name, conclusion or status) of replayed jobs that did not complete
    lost: int                 # "job lost with its machine" lines in the window
    waits: list               # queue wait seconds of the replayed jobs
    window_use: list          # (epoch, registrations in the last 5 min, ours and others) a minute
    org_known: list           # OrgRateKnown samples
    claims: set               # instance ids with an issued/ object made in the window
    issued: collections.Counter    # instance id -> jit.issued events
    claim_taken: collections.Counter
    claim_refused: int
    launched: list            # lifecycle of each machine.launched in the window, "fast" for a size's on_demand_first types
    orphans: list             # (epoch, Orphans) from 10 min after the replay
    orphans_due: float
    lo: float                 # the replay window
    hi: float
    alarms: dict              # alarm name -> state at the end of the replay
    queuewait_samples: float  # QueueWait datapoints published in the window
    waited_asks: int = 0
    max_wait_s: float = 0.0
    dispatched: int = 0           # replayed jobs the identity plane ran, whose waits are read from GitHub's created_at
    dispatched_unmatched: list = dataclasses.field(default_factory=list)
    # instance id -> the dispatched job.records of the window's machines (handed in it). A dispatch size registers no runner:
    # its machine's claim is taken when the dispatcher pairs it with its one job, so a dispatched record stands where
    # jit.issued does
    dispatched_machines: collections.Counter = dataclasses.field(default_factory=collections.Counter)


def handed_machines(records, lo, hi):
    """instance id -> the job.records of dispatched jobs handed to it in [lo, hi], every set's, as the claims are: the handed
    time (start_time) places a record, not its write at the job's end. Pure."""
    return collections.Counter(e["inst"] for e in records if e.get("dispatch") and e.get("inst") and lo <= (T.ts(e.get("start_time")) or 0) <= hi)


def evaluate_scale(s):
    """Gate 2's rows. Pure."""
    rows = []
    done = s.completed == s.replayed and not s.stranded and s.replayed > 0 and not s.lost
    never = max(0, s.replayed - s.completed - len(s.stranded))
    rows.append(Row("completion", f"{s.completed} of {s.replayed} replayed, {s.lost} lost with a machine", "all complete, none stranded, 0 lost", PASS if done else FAIL,
                    "" if done else f"{never} never ran, {len(s.stranded)} ran and did not succeed: {s.stranded[:5]}"))
    if s.waits:
        p50, p90 = T.q(s.waits, 50), T.q(s.waits, 90)
        rows.append(at_most("queue wait p50", p50, QUEUE_P50_S, f"<= {QUEUE_P50_S:g} s"))
        rows.append(at_most("queue wait p90", p90, QUEUE_P90_S, f"<= {QUEUE_P90_S:g} s"))
    else:
        rows += [Row("queue wait p50", "-", f"<= {QUEUE_P50_S:g} s", FAIL, "no started jobs"), Row("queue wait p90", "-", f"<= {QUEUE_P90_S:g} s", FAIL, "no started jobs")]
    limit = REGISTRATION_SHARE * ORG_CAP
    if s.window_use:
        t, peak = max(s.window_use, key=lambda p: p[1])
        known = bool(s.org_known) and min(s.org_known) >= 1
        minutes = range(int(s.lo // 60), math.ceil(s.hi / 60))
        seen = {int(e // 60) for e, _ in s.window_use}
        gaps = [m for m in minutes if m not in seen]
        ok = peak <= limit and known and not gaps
        notes = [] if known else ["the org rate was unknown for part of the window (blind rate only)"]
        if gaps:
            notes.append(f"no datapoint for {len(gaps)} of {len(minutes)} minutes of the replay window, the first at {T.iso(gaps[0] * 60)}: the peak may sit in the gap")
        rows.append(Row("org registrations per 5 min", f"max {peak:.0f} at {T.iso(t)}", f"<= {limit:.0f} (80% of {ORG_CAP}), a datapoint every minute", PASS if ok else FAIL, "; ".join(notes)))
    else:
        rows.append(Row("org registrations per 5 min", "-", f"<= {limit:.0f} (80% of {ORG_CAP})", FAIL, "no RegistrationWindowUse datapoints"))
    # A scale set's machine is claimed by its grant, which writes jit.claim, and must then register. The dispatcher claims a
    # machine when it pairs it with a job, and writes no jit.claim: a machine it spends before the hand-off (its JOB send
    # failed, AWS took it back) keeps a claim and runs nothing, which is the fence working. Neither may run a job unclaimed
    # or a second job.
    disp = s.dispatched_machines
    twice = (sorted(i for i, n in s.issued.items() if n > 1) + sorted(i for i, n in s.claim_taken.items() if n > 1 and s.issued.get(i, 0) <= 1)
             + sorted(i for i, n in disp.items() if n > 1))
    ran = set(s.issued) | set(disp)
    unregistered = sorted((s.claims & set(s.claim_taken)) - set(s.issued))
    spent = sorted(s.claims - set(s.claim_taken) - ran)
    unclaimed = sorted(ran - s.claims)
    one = not twice and not unregistered and not unclaimed and bool(s.claims)
    notes = [f"the fence refused {s.claim_refused} duplicate grant(s)"] if s.claim_refused else []
    if spent:
        notes.append(f"{len(spent)} dispatch machine(s) spent after their claim, with no job: {spent[:3]}")
    rows.append(Row("one runner per machine", f"{len(s.claims)} claims, {len(s.issued)} registrations, {len(disp)} dispatched, {len(twice)} claimed twice",
                    "a grant's claims = registrations, every registration and hand-off claimed, 0 twice", PASS if one else FAIL,
                    f"granted, not registered {unregistered[:3]}, registered or dispatched, not claimed {unclaimed[:3]}, twice {twice[:3]}; fence refused {s.claim_refused}" if not one else
                    "; ".join(notes)))
    if s.orphans:
        peak = max(v for _, v in s.orphans)
        rows.append(Row("orphans 10 min after", f"max {peak:.0f}", "0", PASS if peak == 0 else FAIL))
    else:
        rows.append(Row("orphans 10 min after", "-", "0", FAIL, f"no Orphans datapoint at {T.iso(s.orphans_due)}+: run it after then"))
    # the share is of the launches on_demand_share bounds: a fast-* launch (an on_demand size, or an on_demand_first type)
    # is outside it, in neither the count nor the whole
    od = sum(1 for l in s.launched if l not in ("spot", "fast"))
    fast = sum(1 for l in s.launched if l == "fast")
    bounded = len(s.launched) - fast
    share = od / bounded if bounded else (0.0 if s.launched else None)
    rows.append(Row("on-demand share", "-" if share is None else f"{100 * share:.1f}% ({od} of {bounded})", f"<= {100 * ON_DEMAND_SHARE:.0f}%",
                    PASS if share is not None and share <= ON_DEMAND_SHARE else FAIL,
                    "no machine.launched events" if not s.launched else f"{fast} of an on_demand size or on_demand_first type, outside the share" if fast else ""))
    firing = sorted(n for n, st in s.alarms.items() if st == "ALARM")
    rows.append(Row("alarms at the end", f"{len(firing)} in ALARM of {len(s.alarms)}", "0 in ALARM", PASS if not firing and s.alarms else FAIL,
                    f"firing: {firing}" if firing else "" if s.alarms else "no alarms listed"))
    pub = s.queuewait_samples or 0
    rows.append(Row("QueueWait published", f"{pub:.0f} samples", "> 0", PASS if pub > 0 else FAIL, f"{len(s.waits)} jobs started in the replay"))
    return rows + dispatched_row(s.dispatched, s.dispatched_unmatched)


# ---------------------------------------------------------------------------------------------------------------------
# Arrival traces: what replay.sh drives.
# ---------------------------------------------------------------------------------------------------------------------

LABEL = re.compile(r"^(?:blacksmith-(\d+)vcpu-ubuntu-\d+|superci-(\d+)cpu)$")


def superci_label(labels):
    """superci-<n>cpu for a job that asked for Blacksmith's or superci's Linux x64 runner of a size superci has, else None."""
    for l in labels or []:
        m = LABEL.match(l)
        if m and int(m.group(1) or m.group(2)) in SIZES:
            return f"superci-{m.group(1) or m.group(2)}cpu"
    return None


def build_trace(jobs, start, hours=1, bucket_s=60, source=None):
    """The arrival trace of REST jobs created from `start` for `hours`: each Linux job's creation offset, label and run
    time. Jobs that never ran (skipped, or cancelled before a runner took them) and other runner kinds are counted, not listed. Pure."""
    lo, hi = start, start + 3600 * hours
    legs, dropped = [], collections.Counter()
    for j in jobs:
        created = T.ts(j.get("created_at"))
        if created is None or not (lo <= created < hi):
            continue
        label = superci_label(j.get("labels"))
        if label is None:
            dropped["other runner: " + (",".join(j.get("labels") or []) or "none")] += 1
        elif not (j.get("started_at") and j.get("completed_at")) or j.get("conclusion") == "skipped":
            dropped[f"{label} job that did not run ({j.get('conclusion') or j.get('status')})"] += 1
        else:
            legs.append({"t": round(created - lo, 1), "label": label, "duration_s": round(max(1.0, T.ts(j["completed_at"]) - T.ts(j["started_at"])), 1),
                         "name": j["name"], "run": j["run_id"]})
    legs.sort(key=lambda l: l["t"])
    return {"version": 1, "start": T.iso(lo), "hours": hours, "bucket_s": bucket_s, "source": source or {},
            "dropped": dict(dropped), "jobs": legs}


# ---------------------------------------------------------------------------------------------------------------------
# Sources.
# ---------------------------------------------------------------------------------------------------------------------

def gh_raw(path, ref="main"):
    """A file of the repository at ref, read on the App's contents token (Contents: read, megpt-mono alone). With none the command refuses and says how to go without."""
    try:
        p = T.AUTH.gh(["api", "-H", "Accept: application/vnd.github.raw", f"repos/{REPO}/contents/{path}?ref={ref}"], scope="contents")
    except T.apptoken.AppTokenRefused as e:
        raise T.apptoken.AppTokenRefused(f"{e}\nTo make no such call, pass --limits FILE: a copy of {path} from main.") from None
    if p.returncode:
        raise SystemExit(f"gh api contents/{path}@{ref}: {p.stderr.strip()[:300]}")
    return p.stdout


def runs_of(gh, workflow, lo, hi):
    """Runs of a workflow (or of every workflow when None) created in [lo, hi]. GitHub lists at most 1,000 for a query, so a
    window that holds more is halved first."""
    past = hi < time.time() - 600
    base = f"actions/workflows/{workflow}/runs" if workflow else "actions/runs"
    window = f"created={T.iso(lo)}..{T.iso(hi)}"
    if gh.api(f"{base}?{window}&per_page=1", keep=past)["total_count"] > 1000 and hi - lo > 2:
        mid = (lo + hi) // 2
        runs = {r["id"]: r for r in runs_of(gh, workflow, lo, mid) + runs_of(gh, workflow, mid + 1, hi)}
        return sorted(runs.values(), key=lambda r: r["created_at"])
    out, page = [], 1
    while True:
        d = gh.api(f"{base}?{window}&per_page=100&page={page}", keep=past)
        out += d["workflow_runs"]
        if len(d["workflow_runs"]) < 100:
            return out
        page += 1


def job_matcher(pattern):
    """A test of a GitHub job name: is it a leg of the job named `pattern`? A plain name is matches()'s rule; a name with `*` (keymap.py's
    pattern of a name written with an expression, `page *`) matches anything there, with GitHub's ` (<matrix values>)` after it or not."""
    if "*" not in pattern:
        return lambda name: matches(name, pattern)
    rx = re.compile("".join(".*" if part == "*" else re.escape(part) for part in re.split(r"(\*)", pattern)) + r"(?: \(.*\))?")
    return lambda name: rx.fullmatch(name) is not None


def key_legs(a):
    """[(workflow, leg name pattern)] of the key's job: --workflow and --job-name (default: the job), then each --also-leg `WORKFLOW=PATTERN`. A job whose
    legs are in several workflows' runs (a reusable workflow with several callers, or that also runs on its own: keymap.py's `legs`) is judged over
    all of them, each workflow's legs by its own pattern (`<caller job> / <job>` in a caller's run, the bare name in its own)."""
    legs = [(a.workflow, a.job_name or a.job)]
    for item in a.also_leg or []:
        wf, sep, pattern = item.partition("=")
        if not (wf and sep and pattern):
            raise SystemExit(f"refusing: --also-leg {item!r} is not WORKFLOW=PATTERN")
        legs.append((wf, pattern))
    return legs


def leg_namer(legs, bare):
    """leg_of(workflow, name, record=False) -> (the leg's name as the key's shards know it, why not): the legs of a job in several workflows' runs, REST's and the
    listener's records'. A REST name is `<caller job's name> / <its name>` inside a caller's run and the bare name in the workflow's own run; a record
    names the job as its message did, bare or prefixed (the record's workflow is the called file, so only the run it belongs to says the caller). The
    shard name is the leg's pattern's own prefix, so a leg of either fleet pairs with its other half in its caller's runs: the caller job's own name when
    it has no expression in it (REST's name exactly), else with the `*` as the pattern has it (`page * / select 1`: the record cannot tell which page).
    why is "ambiguous" for a bare name in a workflow with several caller jobs of the key, which the name does not tell apart, else "no". Only a record's name
    (record=True) may be bare in a caller's run: REST's never is. `bare` is the job's name in its own workflow (a pattern); with one leg the name is returned as it is."""
    pats = collections.defaultdict(list)
    for wf, p in legs:
        pats[wf].append(p)

    def prefix_of(p):
        return p[:-len(bare) - 3] if bare and p != bare and p.endswith(" / " + bare) else None

    def leg_of(workflow, name, record=False):
        ps = pats.get(workflow, [])
        for p in ps:
            if job_matcher(p)(name):
                pre = prefix_of(p)
                if pre is None or "*" not in pre:
                    return name, None
                m = re.fullmatch("".join(".*?" if part == "*" else re.escape(part) for part in re.split(r"(\*)", pre)) + r" / (.*)", name, re.S)
                return (pre + " / " + m.group(1) if m else name), None
        if record and len(legs) > 1 and bare and job_matcher(bare)(name):
            callers = [p for p in ps if prefix_of(p) is not None]
            if len(callers) == 1:
                return prefix_of(callers[0]) + " / " + name, None
            if len(callers) > 1:
                return None, "ambiguous"
        return None, "no"
    return leg_of


def record_legs_of(recs, legs, bare, run_workflow, leg_of, left_out):
    """The listener's records that are legs of a key whose job is in several workflows' runs, each renamed to its leg's name (leg_namer). A record's workflow is the
    called file, or for a dispatched job the caller's, so the workflow of the run it belongs to (run_workflow, from the runs listed) says the caller. A record named
    like a leg whose run is not in the listing is left out and counted (left_out["unlisted"]), as one whose caller job its bare name does not tell
    (left_out["ambiguous"]): none is guessed."""
    could = [job_matcher(p) for _, p in legs] + ([job_matcher(bare)] if bare else [])
    out = []
    for e in recs:
        name = e.get("name") or ""
        if not any(m(name) for m in could):
            continue
        workflow = run_workflow.get(e.get("run"))
        if workflow is None:
            left_out["unlisted"] += 1
            continue
        leg, why = leg_of(workflow, name, True)
        if leg is None:
            if why == "ambiguous":
                left_out[why] += 1
            continue
        out.append(e if leg == name else dict(e, name=leg))
    return out


class BudgetFloor(SystemExit):
    """The App's core read budget is down to the floor this command keeps: no more GitHub reads. Exit 2, a refusal (no check), never a verdict."""


class Refused(BudgetFloor):
    """A check the gate will not make, with why: exit 2, no check and no verdict."""


class ReadBudget:
    """GitHub.guard: before every STEP-th call it asks GET /rate_limit (which no budget counts) and refuses the call when fewer than floor + STEP
    core reads remain. Calls are counted under a lock, so jobs_of's workers make at most STEP calls between two asks, and the command never
    spends the budget under the floor. The budget is the installation's, shared with every session on it."""
    STEP = 50

    def __init__(self, floor, step=STEP):
        self.floor, self.step, self.made, self.left, self.lock = floor, step, 0, None, threading.Lock()

    def remaining(self):
        p = T.AUTH.gh(["api", "rate_limit", "--jq", ".resources.core.remaining"])
        if p.returncode or not p.stdout.strip().isdigit():
            raise BudgetFloor(f"refusing: GitHub's rate limit could not be read ({T.apptoken._clean(p.stderr.strip()[:200])}), so no read is made under the floor of {self.floor}")
        return int(p.stdout.strip())

    def __call__(self):
        with self.lock:
            if self.made % self.step == 0:
                self.left = self.remaining()
            if self.left < self.floor + self.step:
                raise BudgetFloor(f"refusing: the App's GitHub read budget is used up to its floor: {self.left} core reads remained at the last ask, and this "
                                  f"command keeps {self.floor} (after {self.made} reads of its own); the cache keeps what was read, so the next check goes on from there")
            self.made += 1


RUNS_OVERLAP_S = 900  # a run is listed a moment after it is created: each new listing goes back this far over the last
RUNS_PENDING_S = 6 * 3600  # a run unfinished at its last listing and newer than this is listed again with the new ones; an older one is read alone
RUNS_KEPT_S = 3 * 86400  # the index keeps runs this long; a check whose window starts earlier lists its workflow whole again
RUN_FIELDS = ("id", "created_at", "head_branch", "head_sha", "event", "status", "conclusion", "run_attempt", "path")  # what cmd_job reads of a run: GitHub's run carries its repository too


def slim(run):
    return {k: run.get(k) for k in RUN_FIELDS}


def listed_runs(gh, cache_dir, workflow, lo, now, tick):
    """The runs of `workflow` created in [lo, now], from one index of them per workflow in the gate's cache (runs-<workflow>.json), so every
    check of a canary tick shares one listing of each workflow. A tick (its start, epoch) lists a workflow once: the runs created since the
    last listing, less RUNS_OVERLAP_S, and since the oldest run that was unfinished then, so each run's status is as GitHub has it now; an
    unfinished run older than RUNS_PENDING_S is read alone. An index that starts after `lo` is replaced by a whole listing from `lo`."""
    f = os.path.join(cache_dir, "runs-" + re.sub(r"[^\w.-]", "_", workflow) + ".json")
    with open(f + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(f) as fh:
                idx = json.load(fh)
        except (FileNotFoundError, ValueError):
            idx = None
        if idx is None or idx["lo"] > lo:
            idx = {"lo": lo, "hi": now, "at": now, "runs": {str(r["id"]): slim(r) for r in runs_of(gh, workflow, lo, now)}}
        elif idx["at"] < tick:
            pending = [r for r in idx["runs"].values() if r.get("status") != "completed"]
            recent = [T.ts(r["created_at"]) for r in pending if T.ts(r["created_at"]) >= now - RUNS_PENDING_S]
            for r in pending:
                if T.ts(r["created_at"]) < now - RUNS_PENDING_S:
                    idx["runs"][str(r["id"])] = slim(gh.api(f"actions/runs/{r['id']}", keep=False))
            idx["runs"].update({str(r["id"]): slim(r) for r in runs_of(gh, workflow, int(min([idx["hi"] - RUNS_OVERLAP_S] + recent)), now)})
            idx["hi"] = idx["at"] = now
        if idx["lo"] < now - RUNS_KEPT_S <= lo:
            idx["lo"] = now - RUNS_KEPT_S
            idx["runs"] = {i: r for i, r in idx["runs"].items() if T.ts(r["created_at"]) >= idx["lo"]}
        with open(f + ".tmp", "w") as fh:
            json.dump(idx, fh)
        os.replace(f + ".tmp", f)
    return sorted((r for r in idx["runs"].values() if lo <= T.ts(r["created_at"]) <= now), key=lambda r: r["created_at"])


def shared_text(cache_dir, name, max_age, fetch):
    """fetch()'s text, kept in the gate's cache as `name` and read again only once it is older than max_age seconds (ci-limits.tsv, read once an hour for every check)."""
    f = os.path.join(cache_dir, name)
    with contextlib.suppress(FileNotFoundError):
        if time.time() - os.path.getmtime(f) <= max_age:
            with open(f) as fh:
                return fh.read()
    text = fetch()
    with open(f + ".tmp", "w") as fh:
        fh.write(text)
    os.replace(f + ".tmp", f)
    return text


def sample(items, n):
    """At most n items spread evenly through the list, the same ones on every rerun (so the GitHub cache serves them)."""
    if len(items) <= n:
        return list(items)
    return [items[int(i * len(items) / n)] for i in range(n)]


def stable_sample(runs, n):
    """At most n runs, those of smallest hash of their id, in their order: a run picked for one window is picked for any window of as many runs
    that holds it, so the checks of a tick whose baselines overlap read nearly the same runs (sample's even spread moves with the window)."""
    if len(runs) <= n:
        return list(runs)
    keep = set(sorted((hashlib.sha1(str(r["id"]).encode()).hexdigest(), r["id"]) for r in runs)[:n])
    return [r for r in runs if (hashlib.sha1(str(r["id"]).encode()).hexdigest(), r["id"]) in keep]


def jobs_of(gh, runs, workers=12, attempts="latest", fresh=False):
    """{run id: its jobs} for a list of runs. A run GitHub will not list (a 5xx that outlasts the retries) is left out and
    recorded in gh.skipped; an exhausted rate limit stops the command, since every later call fails the same way."""
    skipped = getattr(gh, "skipped", None)
    if skipped is None:
        skipped = gh.skipped = []

    def one(r):
        try:
            return gh.run_jobs(r["id"], attempts, fresh=True) if fresh else gh.run_jobs(r["id"], attempts)
        except BudgetFloor:
            raise
        except SystemExit as e:
            if "budget is used up" in str(e) or "rate limit" in str(e).lower():
                raise SystemExit(f"stopping: {e}")
            skipped.append(r["id"])
            return []

    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        got = list(pool.map(one, runs))
    return {r["id"]: j for r, j in zip(runs, got)}


def metric(profile, name, start, end, stat="Maximum", period=60, dimensions=()):
    """[(epoch, value)] of a superci-pull metric, in calls of at most 1,440 datapoints."""
    out, step = [], 1440 * period
    for lo in range(int(start), int(end), step):
        hi = min(int(end), lo + step)
        d = T.aws(profile, "cloudwatch", "get-metric-statistics", "--region", CW_REGION, "--namespace", NAMESPACE, "--metric-name", name,
                  "--start-time", T.iso(lo), "--end-time", T.iso(hi), "--period", str(period), "--statistics", stat, *dimensions)
        out += [(T.ts(p["Timestamp"]), p[stat]) for p in d.get("Datapoints", [])]
    return sorted(out)


def alarm_states(profile, at, now):
    """{alarm: state} of the superci-pull alarms as of `at`: the last StateUpdate not after it, else the current state."""
    d = T.aws(profile, "cloudwatch", "describe-alarms", "--region", CW_REGION, "--alarm-name-prefix", "superci-pull-")
    out = {}
    for a in d.get("MetricAlarms", []) + d.get("CompositeAlarms", []):
        name, state = a["AlarmName"], a["StateValue"]
        if at < now - 120:
            h = T.aws(profile, "cloudwatch", "describe-alarm-history", "--region", CW_REGION, "--alarm-name", name, "--history-item-type", "StateUpdate",
                      "--start-date", T.iso(at - 14 * 86400), "--end-date", T.iso(now))
            items = sorted(((T.ts(i["Timestamp"]), json.loads(i["HistoryData"])) for i in h.get("AlarmHistoryItems", [])), key=lambda p: p[0])
            before = [x for x in items if x[0] <= at]
            after = [x for x in items if x[0] > at]
            state = before[-1][1]["newState"]["stateValue"] if before else after[0][1]["oldState"]["stateValue"] if after else state
        out[name] = state
    return out


def claim_objects(profile, lo, hi):
    """Instance ids of the claims bucket's issued/i-* objects (a policy proof leaves others there) last modified in [lo, hi] (a read-only listing)."""
    d = T.aws(profile, "s3api", "list-objects-v2", "--region", CW_REGION, "--bucket", CLAIMS_BUCKET, "--prefix", "issued/",
              "--query", "Contents[].[Key,LastModified]", "--output", "json")
    return {k.split("/", 1)[1] for k, m in (d or []) if re.fullmatch(r"issued/i-[0-9a-f]+", k) and lo <= T.ts(m) <= hi}


# ---------------------------------------------------------------------------------------------------------------------
# Commands.
# ---------------------------------------------------------------------------------------------------------------------

def unread(gh, allowed=0):
    """A row that fails when GitHub would not list more than `allowed` runs' jobs: the other rows were drawn without them.
    A run that fails every time (GitHub's own 5xx) is named so it can be allowed."""
    skipped = getattr(gh, "skipped", [])
    if not skipped:
        return []
    return [Row("every run read", f"{len(skipped)} skipped", f"<= {allowed}", PASS if len(skipped) <= allowed else FAIL,
                f"GitHub would not list jobs of runs {sorted(skipped)[:5]}: rerun (the cache keeps what was read) or --allow-unread")]


def print_rows(title, rows, verdict_name):
    w = max(len(r.name) for r in rows)
    vw = max(len(r.value) for r in rows)
    print(title)
    for r in rows:
        print(f"  {r.status:5} {r.name:{w}}  {r.value:{vw}}  {r.threshold}" + (f"   [{r.note}]" if r.note else ""))
        for line in r.detail:
            print(f"        {line}")
    bad = [r for r in rows if r.status != PASS]
    if not bad:
        print(f"\n{verdict_name}: PASS")
        return 0
    noisy = all(r.status == NOISE for r in bad)
    print(f"\n{verdict_name}: {'INCONCLUSIVE, add runs' if noisy else 'FAIL'} ({', '.join(r.name for r in bad)})")
    return 1


# Blacksmith's x64 Linux list price, per vCPU-minute, billed by the started minute (tools/cost/cost.py measured it from
# `blacksmith usage`, Nov 10-26).
BLACKSMITH_USD_PER_VCPU_MIN = 0.002


def cost_lines(records, blacksmith_jobs):
    """Lines of AWS's spend per job of each superci size beside Blacksmith's for the same job on the same vCPUs. AWS's is the
    listener's job.record: busy_usd, the machine while it ran the job, and usd, the machine's whole life (one job a machine,
    so a pool machine's idle wait is in it, and at low traffic it is most of it). Blacksmith's is its billed minutes x vCPUs x
    list price, over the jobs it billed: one that ran (a cancelled job that ran is billed), not one skipped or cancelled before
    it started (0 s, no minute billed). A record from before busy_usd was written counts in the whole-life mean only. The ratio
    is of the busy cost. Information, not a row: the canary judges speed and failures, the operator judges this. Pure."""
    busy_by, life_by = {}, {}
    for e in records:
        if e.get("usd") is not None and e.get("set") and e.get("wall_ms"):
            cpu = e["set"].removeprefix("superci-").removesuffix("cpu")
            life_by.setdefault(cpu, []).append(float(e["usd"]))
            if e.get("busy_usd") is not None:
                busy_by.setdefault(cpu, []).append(float(e["busy_usd"]))
    bs_by = {}
    for j in blacksmith_jobs:
        m = next((re.match(r"blacksmith-(\d+)vcpu", l) for l in j.get("labels") or [] if re.match(r"blacksmith-(\d+)vcpu", l)), None)
        st, done = T.ts(j.get("started_at")), T.ts(j.get("completed_at"))
        if m and st and done and done > st and j.get("conclusion") != "skipped":
            bs_by.setdefault(m.group(1), []).append(math.ceil((done - st) / 60) * int(m.group(1)) * BLACKSMITH_USD_PER_VCPU_MIN)
    mean = lambda xs: sum(xs) / len(xs)
    lines = []
    for cpu in sorted(set(life_by) | set(bs_by), key=lambda c: int(c) if c.isdigit() else 0):
        busy, life, b = busy_by.get(cpu, []), life_by.get(cpu, []), bs_by.get(cpu, [])
        busy_s = f"busy ${mean(busy):.4f} a job (n={len(busy)})" if busy else "busy: no record with busy_usd"
        aws = f"AWS {busy_s}, whole life ${mean(life):.4f} (n={len(life)})" if life else "AWS: no job.record with a cost"
        bs = f"Blacksmith {cpu}vcpu ${mean(b):.4f} (n={len(b)})" if b else f"Blacksmith {cpu}vcpu: no billed job"
        ratio = ""
        if life and b and mean(b) > 0:
            ratios = ([f"busy {mean(busy) / mean(b):.2f}x"] if busy else []) + [f"whole life {mean(life) / mean(b):.2f}x"]
            ratio = f": AWS {', '.join(ratios)}"
        lines.append(f"cost superci-{cpu}cpu: {aws}, {bs}{ratio}")
    return lines


def window_cost_line(spend, hours, records):
    """The line that decides the move: superci's whole spend over a window (every machine-second, idle pools included, from
    the listener's SpendPerHourUSD) over the jobs it served in it (every set's job.records with a wall), beside what Blacksmith
    bills for the same jobs (each one's billed minutes x its size's vCPUs x list price). Pure."""
    served = [e for e in records if e.get("wall_ms") and e.get("set")]
    if spend is None or not served:
        return f"cost of the window: no {'spend metric' if spend is None else 'job served'} over its {hours:.2f} h"
    spend_usd, found, expected = spend
    def vcpus(set_name):
        m = re.match(r"superci-(\d+)cpu", set_name)
        return int(m.group(1)) if m else 0
    bs = sum(math.ceil(e["wall_ms"] / 60000) * vcpus(e["set"]) * BLACKSMITH_USD_PER_VCPU_MIN for e in served)
    ratio = f": AWS {spend_usd / bs:.2f}x" if bs > 0 else ""
    gaps = f" [{found} of {expected} five-minute spend points: the rest read as the mean]" if found < expected else ""
    return (f"cost of the window ({hours:.2f} h): superci ${spend_usd:.2f} for {len(served)} jobs, ${spend_usd / len(served):.4f} a job;"
            f" Blacksmith ${bs:.2f} for the same jobs, ${bs / len(served):.4f} a job{ratio}{gaps}")


def spend_over(points, lo, hi):
    """(USD, points found, points expected) over [lo, hi] from the listener's SpendPerHourUSD five-minute averages (it publishes
    a point a minute, so an average is the bucket's mean rate): the mean rate x the window's hours, so partial buckets at the
    edges count for the time they cover, not five minutes each. None with no point. Pure."""
    if not points:
        return None
    rate = sum(v for _, v in points) / len(points)
    return rate * (hi - lo) / 3600, len(points), max(1, math.ceil((hi - lo) / 300))


def window_spend(profile, lo, hi):
    """spend_over of the listener's SpendPerHourUSD over [lo, hi]."""
    return spend_over(metric(profile, "SpendPerHourUSD", lo, hi, "Average", 300), lo, hi)


def show_spread(label, obs, ceiling=None):
    walls = [o for o in obs if o.ok]
    queued = [o for o in obs if o.queue is not None and not o.cancelled]
    for what, get, of, v in (("wall", lambda o: o.wall, walls, wall_sample(obs, ceiling)), ("queue", lambda o: o.queue, queued, queue_sample(obs))):
        if not v:
            print(f"  {label:11} {what:5} n=0")
            continue
        s = spread(v)
        print(f"  {label:11} {what:5} n={s['n']:<4} min {s['min']:7.1f}  p25 {s['p25']:7.1f}  p50 {s['p50']:7.1f}  p75 {s['p75']:7.1f}  p90 {s['p90']:7.1f}  max {s['max']:7.1f}   leg IQR {iqr(v):.1f}  run-to-run IQR {run_spread(of, get):.1f}")


def cmd_job(a):
    split = a.split  # None, or the percent of runs megpt-mono's key sends to superci: one window, both halves of it, no earlier baseline
    if a.until and a.canary:
        raise SystemExit("refusing: --until with --canary: a live canary judges the window up to now")
    # `now` is the window's end: the present, or --until for a window that is over (a key's last routed window, read again by ready.py)
    try:
        now = T.ts(a.until) if a.until else time.time()
    except ValueError:
        now = None
    if now is None or now > time.time():
        raise SystemExit(f"refusing: --until {a.until} is not a past UTC time (YYYY-MM-DDTHH:MM:SSZ)")
    if split is not None and a.baseline_until:
        raise SystemExit("refusing: --baseline-until with --split: a split reads one window, both halves of it, and has no earlier baseline")
    if split is not None and a.max_runs:
        raise SystemExit("refusing: --max-runs with --split: every run of the window is read, since a sample would skew the halves and their ratio")
    gh = T.GitHub(a.repo, T.Cache(a.cache))
    if a.min_remaining:
        gh.guard = ReadBudget(a.min_remaining)
    legs = key_legs(a)
    workflows = list(dict.fromkeys(wf for wf, _ in legs))
    matchers = {wf: [job_matcher(p) for w, p in legs if w == wf] for wf in workflows}
    several = len(legs) > 1
    if several and split is None:
        # Pooled, the walls of the callers' legs move with each window's mix of callers: a key whose legs are in several workflows is judged as a split, whose
        # shards pair a leg with its other half in the same caller's runs, and not otherwise.
        raise Refused(f"refusing: {a.job}'s legs are in the runs of {len(workflows)} workflows ({', '.join(workflows)}) and a whole job's walls would be pooled across "
                      "callers whose mix differs from one window to the next: it is judged only as a split (--split), so no check is made")
    leg_of = leg_namer(legs, a.bare_name)

    def want(workflow, name):
        """Whether a job named `name` in a run of `workflow` is a leg of the key's job."""
        return leg_of(workflow, name)[0] is not None
    since = T.ts(a.since) if a.since else now - 86400
    b_hi = T.ts(a.baseline_until) if a.baseline_until else now
    b_lo = b_hi - 3600 * a.baseline_hours
    if a.window_hours:
        since = max(since, now - 3600 * a.window_hours)  # the canary judges the last hours, so a check reads a bounded window however long ago its key was routed
    if split is not None:
        b_lo, b_hi = since, now
    since, b_lo, floor_lines = clamp_window(a.job, since, b_lo, b_hi, split=split is not None)
    limits = parse_limits(open(a.limits).read() if a.limits else shared_text(a.cache, "ci-limits.tsv", 3600, lambda: gh_raw(LIMITS_PATH)) if a.share_tick else gh_raw(LIMITS_PATH))
    ceiling = next((limits[(wf, a.job)] for wf in workflows if (wf, a.job) in limits), None)
    events = resolve_source(a, since, now) == "events"
    # With the listener's job records the superci window needs no GitHub call: only Blacksmith's side is listed and read.
    lo = b_lo if events else min(since, b_lo)
    if a.share_tick:
        # The recent window from the tick's shared index; a plain key's baseline, a window that has ended, from its own listing, which runs_of caches for good.
        listed, every = [], {}
        for wf in workflows:  # one listing of each workflow, shared by every key of the tick, whatever number of workflows a key's legs are in
            part = listed_runs(gh, a.cache, wf, since, now, a.share_tick)
            if lo < since:
                recent = {r["id"] for r in part}
                part = [r for r in runs_of(gh, wf, lo, min(b_hi, since)) if r["id"] not in recent] + part
            every.update({r["id"]: wf for r in part})
            listed += [dict(r, workflow=wf) for r in part if r.get("status") == "completed"]  # a run in flight is judged once it ends, so its jobs are read once, when they no longer change
        listed.sort(key=lambda r: r["created_at"])
    else:
        listed = sorted((dict(r, workflow=wf) for wf in workflows for r in runs_of(gh, wf, lo, now)), key=lambda r: r["created_at"])
        every = {}
    run_workflow = {r["id"]: r["workflow"] for r in listed}
    every.update(run_workflow)  # a record's run, in flight or not: the workflow whose run it is
    done_ids = {r["id"] for r in listed}
    # The branch only picks which runs are read whole, to bound GitHub calls; which jobs are superci's is decided by the job's own fleet and group below.
    if split is not None:
        # One window of runs, whatever fleet each ran on, every one read: the branch glob bounds both halves alike.
        s_runs, b_runs = [], [r for r in listed if since <= T.ts(r["created_at"]) <= now and fnmatch.fnmatch(r.get("head_branch") or "", a.branch_glob)]
        window_ids = {r["id"] for r in b_runs}
    else:
        s_runs = [] if events else [r for r in listed if since <= T.ts(r["created_at"]) <= now and fnmatch.fnmatch(r.get("head_branch") or "", a.branch_glob)]
        b_runs = [r for r in listed if b_lo <= T.ts(r["created_at"]) <= b_hi and r["id"] not in {x["id"] for x in s_runs}]
        b_runs = (stable_sample if a.share_tick else sample)(b_runs, a.max_runs or (EVENTS_BASELINE_RUNS if events else 300))
    runs = s_runs + b_runs
    by_run = {r["id"]: r for r in runs}
    jobs = []
    for rid, js in jobs_of(gh, runs, attempts="all").items():
        for j in js:
            leg, _ = leg_of(run_workflow[rid], j["name"])
            if leg is not None:
                jobs.append((j if leg == j["name"] else dict(j, name=leg), by_run[rid]))
    rename = (lambda rid, name: leg_of(every.get(rid), name)[0] or name) if several else None
    left_out = collections.Counter()
    dispatched, unmatched = 0, []
    listed_legs, record_legs = [j for j, r in jobs], []  # a split places each run by every leg of it: GitHub's, superci's included, and the records'
    if events:
        jobs = [(j, r) for j, r in jobs if not is_superci(j, a.superci_group)]  # a sampled baseline run can hold superci jobs too: they come from the records alone
        recs = [e for e in job_records(a.profile, since, now + 600) if fnmatch.fnmatch(record_branch(e), a.branch_glob)
                and since <= (T.ts(e.get("queue_time") or e.get("finish_time")) or 0) <= now
                and (not a.share_tick or not e.get("dispatch") or e.get("run") in done_ids)]
        recs = record_legs_of(recs, legs, a.bare_name, every, leg_of, left_out) if several else [e for e in recs if record_workflow(e) in matchers and want(record_workflow(e), e.get("name") or "")]
        if split is not None:
            recs = [e for e in recs if e.get("run") in window_ids]  # a record of a run the window does not hold is not in its halves
        records, dispatched, unmatched = with_github_created(gh, recs, a.superci_group, rename)
        record_legs = records
        jobs += [(j, {"head_branch": j["head_branch"], "head_sha": ""}) for j in records]
    jobs_all = [j for j, r in jobs]
    if split is not None:
        by_fleets = run_fleets(listed_legs + record_legs)
        faults = {rid for rid, f in by_fleets.items() if len(f) > 1}  # a run with legs on both fleets is in neither half
        S_jobs = [j for j, r in jobs if is_superci(j, a.superci_group) and j["run_id"] not in faults]
        B_jobs = [j for j, r in jobs if fleet_or_label(j) == "blacksmith" and j["run_id"] not in faults]
    else:
        S_jobs = [j for j, r in jobs if is_superci(j, a.superci_group) and since <= T.ts(j["created_at"]) <= now]
        B_jobs = [j for j, r in jobs if fleet_or_label(j) == "blacksmith" and b_lo <= T.ts(j["created_at"]) <= b_hi]
    S_jobs, B_jobs, queue_out = like_for_like(S_jobs, B_jobs, listed)
    runs_by_job = {j["id"]: r for j, r in jobs}
    wall_from = ""
    if split is not None:
        # A split's superci wall is the listener's record, never GitHub's started to completed (which includes a dispatched job's wait for a machine). From the
        # records (--superci-source events) the jobs already are the records; from GitHub they are matched to the window's records, where there are any.
        wall_from = "the listener's job.record wall_ms"
        if not events:
            try:
                window_recs = [e for e in job_records(a.profile, since, now + 600) if fnmatch.fnmatch(record_branch(e), a.branch_glob) and e.get("run") in window_ids]
                window_recs = record_legs_of(window_recs, legs, a.bare_name, every, leg_of, left_out) if several else [
                    e for e in window_recs if record_workflow(e) in matchers and want(record_workflow(e), e.get("name") or "")]
            except Exception as e:  # a read of the records that fails leaves GitHub's wall, said aloud: the check still runs
                window_recs, wall_from = [], f"GitHub's started to completed (the listener's records were not read: {type(e).__name__}), which includes a dispatched job's wait for a machine"
            else:
                wall_from = "GitHub's started to completed (no job.record in the window), which includes a dispatched job's wait for a machine"
            S_jobs = with_record_walls(S_jobs, window_recs)
            matched = sum(1 for j in S_jobs if j.get("wall_ms"))
            if window_recs:
                wall_from = (f"the listener's job.record wall_ms, matched to {matched} of {len(S_jobs)} of GitHub's superci jobs (the rest keep GitHub's started to "
                             "completed, which includes a dispatched job's wait for a machine)") if matched else (
                             "GitHub's started to completed (no job.record matched a job in the window), which includes a dispatched job's wait for a machine")
    S = [o for o in (is_obs(j, runs_by_job[j["id"]], record_wall=split is not None) for j in S_jobs) if o]
    B = [o for o in (is_obs(j, runs_by_job[j["id"]]) for j in B_jobs) if o]
    if events and any(not o.ok and not o.cancelled for o in B):
        # A superci failure is excused when Blacksmith failed the same commit; a record has no commit, so its run's head is read, for the failures alone.
        S = [o if o.ok or o.cancelled else dataclasses.replace(o, sha=gh.api(f"actions/runs/{o.run_id}").get("head_sha") or "") for o in S]
    if events and ceiling is not None:
        # a record cannot say timed_out; a failure that ran to the job's ceiling is one, and counts at the ceiling as GitHub's would
        S = [dataclasses.replace(o, timed_out=True) if not o.ok and not o.cancelled and o.wall is not None and o.wall >= ceiling - TIMEOUT_SLACK_S else o for o in S]
    source = NAME_SOURCES.get(a.job)
    tests = None
    if source is not None:
        candidates = [o for o in S if not o.ok and not o.cancelled and not excused(o, list(S) + list(B))]
        tests = gather_tests(gh, T.Cache(a.cache), source, a.job, candidates, {j["id"]: j for j in S_jobs}, events, listed, (b_lo, b_hi), a.max_test_reads,
                             only_runs={j["run_id"] for j in B_jobs} if split is not None else None)  # a split: red on main from the window's Blacksmith half
    unexplained = []
    finished = [j for j in S_jobs if j.get("completed_at") and (j.get("run_attempt") or 1) == 1 and j.get("conclusion") in OUTCOMES]  # a rerun's created_at is its first attempt's: no timeline
    if events:
        finished = [timeline_job(j) for j in finished if j.get("started_at")]
    if finished:
        ev = T.gather(a.profile, finished, before=3 * 3600, legacy=a.legacy)
        unexplained = [t.unexplained for t in (T.build(j, ev) for j in finished) if t.wall is not None]
    read_from = f"jobs read from {len(runs)} runs of the split window" if split is not None else f"jobs read from {len(s_runs)} superci-window and {len(b_runs)} baseline runs"
    print(f"gate job {a.job}  workflow {', '.join(workflows)}  ({len(listed)} runs listed, {read_from}, {gh.calls} GitHub calls)")
    if split is not None:
        print(f"  split @{split}: one window of runs, each in the half of the fleet its legs ran on, a run on both set aside; no earlier baseline (--baseline-hours is unused)")
        print(f"  split @{split}: wall is compared per shard (a leg's name without its fleet label), superci's from {wall_from}")
        print(f"  split @{split}: queue + wall (median and p90) is what rolls a split back for speed (a rerun's queue wait is not real and a leg cancelled in the queue has no wall: neither is a sample); the per-shard wall rows and the pooled queue wait are report-only")
    reads = (f"GitHub read for every run of the window, to place its legs" if split is not None else "no GitHub call") if not dispatched else f"GitHub read for the created_at of {dispatched} dispatched jobs"
    print(f"  superci: " + (f"{len(S_jobs)} jobs from the listener's job records ({reads}), on branches {a.branch_glob}" if events
                            else f"runner group {a.superci_group}, runs read whole from branches {a.branch_glob}") + f", created {T.iso(since)} to {T.iso(now)}")
    print(f"  blacksmith: " + ("the same window, " if split is not None else "") + f"created {T.iso(b_lo)} to {T.iso(b_hi)}; ceiling " + (f"{ceiling:g} s ({LIMITS_PATH})" if ceiling is not None else f"none (no {' or '.join(workflows)} / {a.job} row)"))
    for line in floor_lines:
        print(f"  {line}")
    if any(queue_out):
        print(f"  queue runs left out: superci {len(queue_out[0])}, Blacksmith {len(queue_out[1])} ({QUEUE_BRANCH}*: like with like, PR and main runs only, in every row)")
    if tests is None:
        print(f"  failing tests: no test-name source for {a.job} (only {', '.join(NAME_SOURCES)} have one): the failures row counts a superci failed job as one failure, as before")
    else:
        print(f"  failing tests: {source.what}, {tests.logs} log read{'' if tests.logs == 1 else 's'} from GitHub this check (the rest cached); a superci failure counts when a failing test is in no failed "
              f"Blacksmith main job of {'the window' + chr(39) + 's Blacksmith half' if split is not None else 'the baseline window'} ({tests.main_runs} main run{'' if tests.main_runs == 1 else 's'} ended red, {tests.main_failed} failed job{'' if tests.main_failed == 1 else 's'} read, {len(tests.red)} test{'' if len(tests.red) == 1 else 's'} red there)")
    if several and events:
        print(f"  job records of a key in {len(workflows)} workflows: the caller of each is its run's workflow (not the record's workflow_ref); left out: "
              f"{left_out['unlisted']} named like a leg whose run the listing lacks, {left_out['ambiguous']} whose caller job (several in one workflow) their bare name does not tell")
    print(f"  rerun attempts: {sum(1 for j in S_jobs + B_jobs if (j.get('run_attempt') or 1) > 1)} counted for failures and wall time, not for queue wait (a rerun keeps its first attempt's created_at, so its queue wait is not real)")
    cancelled = cancelled_by_fleet(S_jobs + B_jobs if split is not None else
                                   [j for j in jobs_all if (fleet_or_label(j) == "superci" and since <= T.ts(j["created_at"]) <= now and j["run_id"] not in queue_out[0])
                                    or (fleet_or_label(j) == "blacksmith" and b_lo <= T.ts(j["created_at"]) <= b_hi and j["run_id"] not in queue_out[1])])
    print("  cancelled (no outcome; counted in wall and queue wait as lower bounds, never as runs or failures): " + ", ".join(f"{f} {cancelled.get(f, (0, 0))[0]} run{'' if cancelled.get(f, (0, 0))[0] == 1 else 's'} ({cancelled.get(f, (0, 0))[1]} job{'' if cancelled.get(f, (0, 0))[1] == 1 else 's'})" for f in ("superci", "blacksmith")))
    print("  quantiles are interpolated (wall over successful runs and timed-out ones at the ceiling, queue wait over every first attempt):")
    show_spread("superci", S, ceiling)
    show_spread("blacksmith", B, ceiling)
    print("  spend per job (not judged; AWS's from the listener's records, Blacksmith's at its list price):")
    for line in cost_lines(recs if events else [], B_jobs) or ["no superci records or Blacksmith jobs to price"]:
        print(f"  {line}")
    try:
        print("  " + window_cost_line(window_spend(a.profile, since, now), (now - since) / 3600, job_records(a.profile, since, now) if events else []))
    except Exception as e:  # the spend is information: a CloudWatch failure never stops a check
        print(f"  cost of the window: not read ({type(e).__name__})")
    print()
    rows = (evaluate_job(S, B, ceiling, unexplained, tests=tests, split=split is not None) + (split_rows(split, by_fleets) if split is not None else [])
            + dispatched_row(dispatched, unmatched) + unread(gh, a.allow_unread))
    code = print_rows("criteria", rows, f"gate 1 for {a.job}")
    if split is not None and (line := sizes_json(rows)):
        print(f"sizes-json {line}")  # not `canary `: canary.sh's verdict is the line that starts so
    if not a.canary:
        return code
    alarms = alarm_states(a.profile, now, now)
    sets = job_sets(S_jobs, B_jobs)
    reasons = canary_verdict(rows, alarms, sets)
    paging = sorted(n for n, st in alarms.items() if st == "ALARM" and n not in rollback_alarms(alarms, sets))
    print(f"\njudged on: {judged_on(alarms, sets)}")
    broken = [f"{r.name}: {r.value}" + (f" (run {', '.join(map(str, sorted(faults)[:5]))})" if r.name == ROUTING_ROW else "") for r in rows if r.name in SPLIT_ROWS and r.status == FAIL] if split is not None else []
    line = canary_line(a.job, split, reasons, paging, broken, [r for r in rows if not (several and r.name == RAMP_ROW)])
    print(line + ("   [ramp: no, a key judged over several workflows is judged only as a split]" if several else ""))
    return ROLLBACK if reasons else KEEP


def canary_line(job, split, reasons, paging, broken, rows):
    """The line canary.sh logs (its grep is `^canary `): the verdict, then the notes that roll nothing back: the paging alarms, a split's routing faults and, in a split,
    whether it is ready to ramp (RAMP_ROW). Pure."""
    ramp = next((r for r in rows if r.name == RAMP_ROW), None)
    return (f"canary {job}{'' if split is None else f'@{split}'}: " + (f"ROLL BACK ({'; '.join(reasons)})" if reasons else "KEEP") + (f"   [paging, no rollback: {paging}]" if paging else "")
            + (f"   [split, no rollback: {'; '.join(broken)}]" if broken else "")
            + (f"   [ramp: {'ready' if ramp.status == PASS else ramp.note}]" if ramp else ""))


def collect_scale(a):
    now = time.time()
    lo, hi = T.ts(a.since), T.ts(a.until)
    gh = T.GitHub(a.repo, T.Cache(a.cache))
    if resolve_source(a, lo - 60, now) == "events":
        # the replay's jobs are the listener's own records: no run is listed and no job is read from GitHub
        # a job queued up to 5 minutes after `hi` belongs to a run created before it, as on GitHub's path; records are written when jobs
        # finish, so the read runs 2 hours past `hi`, longer than any replayed job
        recs = [e for e in job_records(a.profile, lo - 60, hi + 7200) if record_workflow(e) == a.workflow and fnmatch.fnmatch(record_branch(e), a.branch_glob)
                and lo - 60 <= (T.ts(e.get("queue_time") or e.get("finish_time")) or 0) <= hi + 300]
        jobs, dispatched, unmatched = with_github_created(gh, recs, a.superci_group)
    else:
        dispatched, unmatched = 0, []
        # a workflow that lives only on the load branches has no file name GitHub resolves, so every run is listed and matched by path
        runs = [r for r in runs_of(gh, None, lo - 60, hi) if os.path.basename(r.get("path") or "") == a.workflow and fnmatch.fnmatch(r.get("head_branch") or "", a.branch_glob)]
        jobs = [j for js in jobs_of(gh, runs).values() for j in js if j.get("conclusion") != "skipped"]
    started = [j for j in jobs if j.get("started_at") and j.get("runner_group_name") == a.superci_group]
    waits = [T.ts(j["started_at"]) - T.ts(j["created_at"]) for j in started]
    stranded = [(j["name"], j.get("conclusion") or j.get("status")) for j in jobs if j.get("conclusion") != "success"]
    with open(a.trace) as fh:
        replayed = len(json.load(fh)["jobs"])
    tail = 300
    ev = T.listener_events(a.profile, lo - tail, hi + tail)
    lost = T.insights(a.profile, CW_REGION, T.LISTENER_GROUP, 'fields @message | filter msg = "job lost with its machine" | stats count(*) as n', lo - tail, hi + tail)
    lost_n = int(lost[0]["n"]) if lost else 0
    in_window = lambda e: lo - tail <= e["t"] <= hi + tail
    issued = collections.Counter(e["inst"] for e in ev if e["ev"] == "jit.issued" and in_window(e) and e.get("inst"))
    taken = collections.Counter(e["inst"] for e in ev if e["ev"] == "jit.claim" and e.get("result") == "taken" and in_window(e))
    refused = sum(1 for e in ev if e["ev"] == "jit.claim" and e.get("result") == "refused" and in_window(e))
    launched = ["fast" if (e.get("step") or "").startswith("fast-") else e.get("lifecycle") or "on-demand"
                for e in ev if e["ev"] == "machine.launched" and lo <= e["t"] <= hi]
    grants = [e for e in ev if e["ev"] == "jit.granted" and in_window(e)]
    # a record is written when its job ends, so the read runs 2 hours past the window
    handed = handed_machines(job_records(a.profile, lo - tail, hi + 7200), lo - tail, hi + tail)
    due = hi + ORPHAN_WAIT_S
    return Scale(replayed=replayed, completed=sum(1 for j in jobs if j.get("conclusion") == "success"), stranded=stranded, lost=lost_n, waits=waits,
                 window_use=metric(a.profile, "RegistrationWindowUse", lo, hi + tail), org_known=[v for _, v in metric(a.profile, "OrgRateKnown", lo, hi + tail, "Minimum")],
                 claims=claim_objects(a.profile, lo - tail, hi + tail), issued=issued, claim_taken=taken, claim_refused=refused, launched=launched,
                 orphans=[p for p in metric(a.profile, "Orphans", due, due + 120) if p[0] <= now], orphans_due=due, lo=lo, hi=hi,
                 alarms=alarm_states(a.profile, hi, now),
                 queuewait_samples=sum(v for _, v in metric(a.profile, "QueueWait", lo, hi + tail, "SampleCount")),
                 waited_asks=len(grants), max_wait_s=max((e.get("waited_ms") or 0 for e in grants), default=0) / 1000,
                 dispatched=dispatched, dispatched_unmatched=unmatched, dispatched_machines=handed), gh


def cmd_scale(a):
    s, gh = collect_scale(a)
    print(f"gate scale  {a.since} to {a.until}  workflow {a.workflow} branches {a.branch_glob}  ({gh.calls} GitHub calls)")
    print(f"  registration token waits (the budget guard, never hidden): {s.waited_asks} grants, longest {s.max_wait_s:.1f} s")
    print()
    return print_rows("criteria", evaluate_scale(s) + unread(gh, a.allow_unread), "gate 2")


def cmd_replay_trace(a):
    gh = T.GitHub(a.repo, T.Cache(a.cache))
    lo = T.ts(a.hour)
    runs = runs_of(gh, None, lo, lo + 3600 * a.hours)
    jobs = [j for js in jobs_of(gh, runs).values() for j in js]
    trace = build_trace(jobs, lo, a.hours, a.bucket, {"repo": a.repo, "runs": len(runs)})
    out = a.out or f"trace-{T.iso(lo)}.json"
    with open(out, "w") as fh:
        json.dump(trace, fh)
    per = collections.Counter(l["label"] for l in trace["jobs"])
    print(f"{out}: {len(trace['jobs'])} jobs from {len(runs)} runs created {T.iso(lo)} + {a.hours} h ({gh.calls} GitHub calls)")
    print(f"  by label: {dict(per)}")
    print(f"  not replayed: {trace['dropped']}")
    print(f"  drive it: pull/bench/replay.sh BRANCH {out}")
    return 0


def split_percent(text):
    """argparse type of --split: one of SPLIT_PERCENTS, megpt-mono's split keys."""
    try:
        n = int(text)
    except ValueError:
        n = None
    if n not in SPLIT_PERCENTS:
        raise argparse.ArgumentTypeError(f"--split is one of {', '.join(map(str, SPLIT_PERCENTS[:-1]))} or {SPLIT_PERCENTS[-1]}, megpt-mono's split keys, not {text!r}")
    return n


def build_parser():
    p = argparse.ArgumentParser(prog="gate", description=__doc__.split("\n")[0])
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "ci-runners"), help="AWS profile of the superci account")
    p.add_argument("--repo", default=REPO)
    p.add_argument("--cache", default=os.path.expanduser("~/.cache/superci-timeline"), help="directory of cached GitHub answers")
    p.add_argument("--legacy", action="store_true", help="rebuild launches and registrations from CloudTrail for a window before the listener's tl events")
    p.add_argument("--personal-token", action="store_true", help="read GitHub on the shared personal token's budget when the superci App's token cannot be had (default: refuse)")
    p.add_argument("--allow-unread", type=int, default=0, help="runs whose jobs GitHub will not list (a persistent 5xx) that the verdict tolerates")
    sub = p.add_subparsers(dest="cmd", required=True)
    j = sub.add_parser("job", help="gate 1: speed parity of one job against Blacksmith")
    j.add_argument("job")
    j.add_argument("--workflow", default="lint-test-backend.yml")
    j.add_argument("--job-name", help="the GitHub name of the job's legs, `*` matching anything (keymap.py's `name`; default: JOB)")
    j.add_argument("--bare-name", help="with --also-leg: the job's name in its own workflow (a pattern, keymap.py's `bare`): a listener record of a job in a reusable workflow "
                   "may carry it without the caller job's prefix, which the run it belongs to gives")
    j.add_argument("--also-leg", action="append", metavar="WORKFLOW=PATTERN", help="more legs of the job, in the runs of another workflow (keymap.py's `legs`: a reusable workflow's callers "
                   "and its own runs): their runs are listed too, and a job there named PATTERN is a leg; repeatable")
    j.add_argument("--share-tick", type=float, default=0, help="the start (epoch) of the canary tick this check is one of: the workflow's runs come from one listing a tick (listed_runs), "
                   "a run is judged once it has ended, and ci-limits.tsv is read once an hour, so the tick's checks share their reads through --cache")
    j.add_argument("--min-remaining", type=int, default=0, help="make no GitHub read once fewer core reads than this remain (ReadBudget); exit 2")
    j.add_argument("--window-hours", type=float, default=0, help="judge at most the last this many hours of the superci window")
    j.add_argument("--since", help="start of the superci window (default: the last 24 h)")
    j.add_argument("--branch-glob", required=True, help="read whole the runs since --since from branches matching this glob ('main' for a canary on main, 'ci/superci-load-pull-*' for load branches); "
                   "a job counts as superci's by its own runner group, so this bounds the GitHub calls and nothing else. Required: with no glob every run would be read whole and --max-runs would bound nothing")
    j.add_argument("--baseline-hours", type=float, default=BASELINE_HOURS, help="Blacksmith's window, ending now")
    j.add_argument("--baseline-until", help="end Blacksmith's window here instead of now (refused with --split)")
    j.add_argument("--until", help="end the superci window (a split's one window) here instead of now: a window that is over, such as a key's last routed one (refused with --canary)")
    j.add_argument("--split", type=split_percent, help=f"judge a split key (SUPERCI_JOBS \"<job>@N\", N one of {', '.join(map(str, SPLIT_PERCENTS))}): read ONE window, --since to now, every run of the job on --branch-glob, "
                   "and hold the runs on superci (the superci half) against the runs on Blacksmith (the other half) of that same window, with no earlier baseline. A run with legs on both fleets "
                   "is a routing fault: reported, in neither half. Report-only rows check the faults and the superci share of runs against N%%")
    j.add_argument("--max-runs", type=int, default=None, help=f"read the baseline's jobs from at most this many runs, spread evenly (GitHub's rate limit is 5,000 an hour; default {EVENTS_BASELINE_RUNS} with the listener's job records, 300 reading superci's side from GitHub); the superci window is always read whole")
    j.add_argument("--superci-source", choices=("auto", "events", "github"), default="auto", help="where superci's jobs are read from: the listener's job.record events (no GitHub call for superci's side), "
                   "GitHub's REST API, or auto (default): events when the window starts after the first record, GitHub before")
    j.add_argument("--max-test-reads", type=int, default=MAX_TEST_READS, help="job logs one check may read to name failing tests (unit-tests, integration); a failure past it counts as unread, a Blacksmith main failure past it excludes nothing")
    j.add_argument("--limits", help="a ci-limits.tsv to read instead of origin/main's")
    j.add_argument("--superci-group", default=T.SUPERCI_RUNNER_GROUP)
    j.add_argument("--canary", action="store_true", help=f"judge a live canary: exit {ROLLBACK} to roll it back (a FAIL of {', '.join(ROLLBACK_ROWS)}, or {', '.join(ROLLBACK_ALARMS)}, or the wait or stall alarm of a set the job ran on, in ALARM), else {KEEP}")
    j.set_defaults(fn=cmd_job)
    s = sub.add_parser("scale", help="gate 2: the plane over a replay window")
    s.add_argument("--from", dest="since", required=True)
    s.add_argument("--to", dest="until", required=True)
    s.add_argument("--workflow", default="superci-load.yml", help="the replay's workflow file")
    s.add_argument("--branch-glob", default="ci/superci-load-pull-*")
    s.add_argument("--trace", required=True, help="the trace the replay drove: its job count is what was replayed, so a push that never created a run is a missing job")
    s.add_argument("--superci-group", default=T.SUPERCI_RUNNER_GROUP)
    s.add_argument("--superci-source", choices=("auto", "events", "github"), default="auto", help="where the replay's jobs are read from: the listener's job.record events (no GitHub call), GitHub's REST API, or auto (default): events when the window starts after the first record")
    s.set_defaults(fn=cmd_scale)
    r = sub.add_parser("replay-trace", help="write a real hour's arrivals for pull/bench/replay.sh")
    r.add_argument("--hour", required=True, help="start of the window, 2026-11-25T14:00:00Z")
    r.add_argument("--hours", type=int, default=1)
    r.add_argument("--bucket", type=int, default=60, help="seconds of arrivals one push of the replay carries")
    r.add_argument("--out")
    r.set_defaults(fn=cmd_replay_trace)
    return p


@T.apptoken.refuse_as_exit
def main(argv=None):
    a = build_parser().parse_args(argv)
    T.AUTH.personal = a.personal_token
    # `job` and `replay-trace` always read GitHub, so a missing App token stops them before any other work; `scale` reads it only
    # for a window the listener's records do not cover, and then refuses at its first call.
    if a.personal_token or a.cmd != "scale":
        T.AUTH.require()
    try:
        return a.fn(a)
    except BudgetFloor as e:
        print(e.code, file=sys.stderr)
        return T.apptoken.REFUSED


if __name__ == "__main__":
    sys.exit(main())
