#!/usr/bin/env python3
"""ready: whether SUPERCI_JOBS may route a set of keys to superci, decided from numbers. Read-only (GitHub on the App's token, AWS as ci-runners).

  ready.py --keys test-go,mind-snapshot@50,verify-tools@50 [--window KEY=SINCE[..UNTIL]]... [--since T [--until T]]
           [--sizes 4cpu,8cpu] [--regions us-east-1,us-east-2] [--profile ci-runners] [--cache DIR] [--stall-state DIR] [--out DIR]
           [--canary-state FILE|s3://...] [--limits FILE] [--json FILE] [--personal-token]

A key is a SUPERCI_JOBS entry: a job (`test-go`) or a split (`mind-snapshot@50`). Each key is judged over a window: the one --window gives it, else
--since/--until; a key routed now has no UNTIL (the window runs to now), a key that is not routed is judged on its last routed window, or on a canary
window passed in. The plane window, which the stall, fallback and quota reads cover, is the union of the keys' windows.

It prints one line per gate and key, size or region, each `PASS` or `FAIL` with its number, its threshold and its n, then one line per key, and last
`READY` or `NOT READY (<each failing gate>)`. Exit 0 only when READY; 1 when NOT READY; 2 when it could not start (no App token, not the superci account).
A gate that cannot be read FAILs and says why: readiness is never inferred from a read that did not answer. A NOISE of the gate's own rows (not enough
runs to judge) FAILs here too, as `FAIL ... (not judged: ...)`.

The gates, and what decides each. Speed, reliability and the safety prerequisites block; cost and the reserve are reported only (REPORT_GATES):
"If it's about as fast, that's good enough. If it's stable and reliable, we should just ship" (andrew, Nov 29).
  1. e2e median, e2e tail (per key)   gate.py's `queue + wall (per shard)` and `queue + wall tail (per shard)` rows (E2E_ROW, E2E_TAIL_ROW: a run-permutation test of the
                                      per-shard ratio, superci over Blacksmith, against 1 + E2E_MARGIN = 1.10 at FALSE_ROLLBACK_RATE), from `gate.py job <job> --split N --since S
                                      --until U` run in this process. A plain key (no @) has no split: the same two functions judge its superci window against Blacksmith's 24 h
                                      before it (canary.sh's --baseline-until SINCE).
  1b. failures (per key)              reliability: the gate's `failures (superci)` row over the same legs: a split's two halves by Fisher's exact test by runs at
                                      FALSE_ROLLBACK_RATE, a plain key by the binomial bound against Blacksmith's run failure rate before its window; not judged (FAIL)
                                      under MIN_SHARD_RUNS runs on a side, e2e's run floor (failures_gate).
  2. stalls (per superci region)      stallrep.py's 20 s rule: a leg stalled when its log was silent over 20 s inside a setup or unnamed `uses:` step; a unit is a run's legs of one
                                      family on one fleet, over the families both ran; Fisher's one-sided p that the region's units stall more than Blacksmith Linux's. FAIL at
                                      p <= 0.01 with at least 2 stalled superci units; not judged under 10 units on either side.
  3. fallbacks (per size)             CloudWatch ResumeFallbacks (a resume EC2 refused, or a resumed machine that did not ask for work in time: the job gets a cold launch; ICE and
                                      quota refusals are not counted, as the listener does not count them) over the draws that resumed or fell back (Resumes + ResumeFallbacks)
                                      in the plane window. At most FALLBACK_SHARE (10%): a fallback leg pays a cold boot (about 48 s against a 13 s resume), and the e2e tail row
                                      judges the p90 of queue + wall, so under 10% of draws falling back the p90 leg is still a resumed one (the gate's p90 rows and gate 2's
                                      on-demand share use the same 10%). Not judged under 10 draws.
  4. queue p90 (per size)             the legs the key gates read (superci's and Blacksmith's, pooled over the keys of the size): superci's queue p90 at or under Blacksmith's p90
                                      + QUEUE_P90_SLACK_S (3 s), the gate's own `queue wait p90` rule. Not judged under CANARY_P90_RUNS (20) runs on either side.
  5. reserve (per size, report-only)  CloudWatch DrawableMachines (the sleepers Draw may resume now, /state's `drawable`) at the last minute, at or over the size's measured wave
                                      need: the most draws not yet replaced at once, plus one (reserve4's model): hand-offs a minute, each out of the reserve for the refill's
                                      lag measured in the Nov 28 wave (WAVE_LAG), maximised over the minutes of --need-days. 4cpu's 262 was measured on Nov 28 from
                                      DispatchHandoffs (NEED_MEASURED); every size is also derived here from the listener's job.record events (a job's start minute is its
                                      hand-off: t_ms - wall_ms), and the larger of the two is the need.
  6. quota (per region)               Service Quotas L-1216C47A (on-demand standard vCPUs) at or over the peak in use (AWS/Usage ResourceCount, vCPU, Standard/OnDemand, the most
                                      in a five minutes over the lookback, which covers every key's window) plus what the keys would add: a split key's Blacksmith half at its
                                      most legs at once x the size's vCPUs (the half that moves at full routing). A plain key's legs were all on superci in its window, inside
                                      the peak. Added to each region: launches may go to either.
  7. canary (plane)                   canaryd's state (on the listener its file, elsewhere its S3 copy): observe read SUPERCI_JOBS and a tick began within 180 s (or a tick is
                                      running, within the tick unit's 4 h), the release probe passed, observe reads, and no listed key has a tick with no check (a no-check
                                      streak). On the listener the two timers must be active (systemctl); elsewhere that is inferred from the fresh observe and tick.
                                      No state anywhere: FAIL "canary not on the host".
  7b. capped rollback (plane)         the last observe read the listener's /state (#131's cap_check), and a pass of `canaryd.py observe --dry-run --listener-state <a capped
                                      copy of the live /state>` recorded by canaryd's ready run within CAP_PROOF_FRESH (cap_proof), or a real capped rollback (cap_rollback).
  7c. identities (per size)           the identities labeled and polling (the lower of IdentitiesLabeled and IdentitiesPolling over the hosts, as identity-starved reads them)
                                      at or over the routed keys' measured peak concurrent legs (ROUTED_PEAK_LEGS: 4cpu 419, 8cpu 432); the end-state target (4cpu 700,
                                      8cpu 500) is a report-only `identity target` row.
  8. cost (plane, report-only)        costline.py: superci's rolling 7-day list-priced spend (every machine-second, idle and reserve EBS included) per job it served, with what
                                      Blacksmith bills the same jobs (billed minutes x vCPUs x $0.002) beside it, each set's line and the split of the last 24 h. Printed as
                                      INFO in every run and kept in the JSON (`cost`) and canaryd's hourly row; it never makes a key or the plane NOT READY.

A key is ready when its e2e and failures gates pass, every size it ran on passes fallbacks, queue p90 and identities, every region passes stalls and
quota, and the canary and capped rollback gates pass. A size no key ran on is printed and gates nothing. GitHub is read on the superci App's token (apptoken; on the listener SUPERCI_TOKEN_LOCAL=1), never under 1,500 remaining: the budget is asked
before the first read and every 50 reads (stallrep.GitHub.guarded, which counts the gate's reads too), and a gate that reaches the floor FAILs.
Its GitHub reads are the canary's (readmodel.py, BUDGET.md): each key's own workflow, job and legs (keymap.py), at most the last --window-hours of
its window (canaryd's WINDOW_HOURS), one listing of each workflow a run shares between its keys and its stall round (gate.py --share-tick), and one
read of each finished run's jobs, kept in --cache. On the listener canaryd.py ready passes GATE_CACHE, which the canary's ticks fill for the same
window, so a run adds the listings and the logs of slow setup steps. Before any jobs are read it lists each workflow and counts the finished runs the
cache lacks (read_plan): a run that would cross the floor stops there and says how many reads it needed, rather than spending the budget and
judging no key. A key keymap.py does not resolve is not judged, and says why.
"""
import argparse
import collections
import contextlib
import dataclasses
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "timeline"))
sys.path.insert(0, os.path.join(HERE, "..", "cost"))
sys.path.insert(0, HERE)
import timeline as T  # noqa: E402
import gate as G  # noqa: E402
import keymap  # noqa: E402
import readmodel  # noqa: E402
import stallrep as SR  # noqa: E402

PASS, FAIL, INFO = "PASS", "FAIL", "INFO"
SIZES = ("2cpu", "4cpu", "8cpu")
REGIONS = SR.REGIONS
FALLBACK_SHARE = 0.10
MIN_DRAWS = 10
# The refill's launch-to-asleep lag inside the Nov 28 wave, P(asleep within x minutes) (reserve4/PROOF.md, wavelag.py; minute resolution): measured for 4cpu
# and taken for every size, since a refill of either size takes the same path (launch, hydrate, pin, hibernate).
WAVE_LAG = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.31, 4: 0.45, 5: 0.61, 6: 0.80, 7: 0.93, 8: 1.0}
# Wave needs measured elsewhere: size -> (need, what measured it).
NEED_MEASURED = {"4cpu": (262, "Nov 28 22Z wave, DispatchHandoffs a minute against WAVE_LAG (reserve4 PROOF.md)")}
NEED_DAYS = 3
QUOTA_CODE = "L-1216C47A"  # Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, vCPUs
FRESH = 180  # canaryd.FRESH: observe and a tick must have run within this
TICK_TIMEOUT = 4 * 3600  # superci-canary.service's TimeoutStartSec: a tick running longer has died
CANARY_S3 = "s3://superci-pull-243891825325/canary-state/state.json"
CANARY_FILE = os.path.join(os.environ.get("CANARY_STATE", "/var/lib/superci-canary"), "state.json")
CANARY_TIMERS = ("superci-canary.timer", "superci-canary-observe.timer")
# What decides (andrew, Nov 29: "If it's about as fast, that's good enough. If it's stable and reliable, we should just ship."): speed (the e2e gates),
# reliability (failures, stalls, fallbacks, queue p90) and the safety prerequisites (canary, capped rollback, quota, identities) block. REPORT_GATES are
# printed in every run, with their numbers, and never make a key or the plane NOT READY: cost (the listener's spend caps are the runaway guard, and nothing
# is held or rolled back on cost) and the reserve (a predictor: what a short reserve costs shows in the queue p90, fallback and e2e gates, which block).
REPORT_GATES = ("cost", "reserve", "identity target")
# Identity headroom. A running superci job holds one identity from hand-off to exit, so a size blocks unless it holds at least the routed keys' measured peak
# concurrent legs of that size (ROUTED_PEAK_LEGS), from fullmove REPORT.md, "(a) Peak concurrent legs and identities", over Blacksmith's jobs of Nov 15-29:
# 4cpu 419, the re-route's 60-key list's running + waiting maximum in the THIN replay of those keys' jobs; 8cpu 432, the larger of that list's 278 and the
# whole size's busiest minute (Nov 23 16:01Z), as the coordinator ruled. A size with no routed key is not checked (2cpu is not in this move).
# IDENTITY_TARGET is what to top up towards, reported and never a gate (like cost): the identity-starved alarm fires at 70% of the identities labeled and
# polling, so the list's peaks / 0.7 plus headroom, 4cpu 419 / 0.7 = 600 +15% = 700 and 8cpu 278 / 0.7 = 397 +25% = 500 (same report and section).
ROUTED_PEAK_LEGS = {"4cpu": 419, "8cpu": 432}
IDENTITY_TARGET = {"4cpu": 700, "8cpu": 500}
IDENTITY_AZS = ("us-east-1a", "us-east-1b")  # alarms.sh's IDENTITY_AZS: IdentitiesPolling is one series a host, summed over these
# canaryd's ready timer proves the capped rollback (a dry run against a capped copy of the listener's /state) before each run, an hour after the last one
# ended; a proof older than this is a timer that stopped.
CAP_PROOF_FRESH = 3 * 3600
FAILURES_ROW = "failures (superci)"


@dataclasses.dataclass(frozen=True)
class Gate:
    """One gate's verdict for one scope: `key <entry>`, `size <n>cpu`, `region <r>` or `plane`."""
    gate: str
    scope: str
    value: str
    threshold: str
    n: str
    status: str
    note: str = ""
    detail: tuple = ()
    gating: bool = True  # False for a size no key ran on: printed with a note saying it gates nothing (key_failures decides what blocks a key)

    @property
    def blocks(self):
        """Whether this gate failing holds a key back (REPORT_GATES only report)."""
        return self.gate not in REPORT_GATES


def account(profile):
    """The one account check (timeline.require_ci_runners), before this process makes any other AWS or GitHub call: an operator's host may export
    another account's keys, which beat AWS_PROFILE. canaryd's `ready` timer runs this on the listener too, where the profile has no keys and the
    instance role answers: the same sts call canary.sh makes on every tick there, and a refusal ends the run with no verdict (canaryd keeps it so)."""
    T.require_ci_runners(["aws", "--profile", profile])


def not_read(gate, scope, why, threshold=""):
    return Gate(gate, scope, "-", threshold, "-", FAIL, f"not read: {why}")


def vcpus(size):
    m = re.match(r"(\d+)cpu$", size or "")
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------------------------------------------------------------------------
# The keys and their windows.
# ---------------------------------------------------------------------------------------------------------------------------------

def parse_keys(text):
    """SUPERCI_JOBS entries, as canary.sh takes them: a job, or a job then @10, @50 or @90."""
    keys = [k.strip() for k in text.split(",") if k.strip()]
    for k in keys:
        job, at, pct = k.partition("@")
        if not job or (at and pct not in {str(p) for p in G.SPLIT_PERCENTS}):
            raise SystemExit(f"refusing: {k!r} is not a SUPERCI_JOBS key (a job, or a job then @10, @50 or @90)")
    if not keys:
        raise SystemExit("refusing: --keys names no key")
    return keys


def parse_window(text):
    """(since, until or None) of `SINCE[..UNTIL]`, epoch seconds."""
    lo, _, hi = text.partition("..")
    try:
        since, until = T.ts(lo), T.ts(hi) if hi else None
    except ValueError:
        since = None
    if since is None or (until is not None and until <= since):
        raise SystemExit(f"refusing: {text!r} is not SINCE[..UNTIL] in UTC (YYYY-MM-DDTHH:MM:SSZ), UNTIL after SINCE")
    return since, until


def windows_of(keys, given, since, until):
    """{key: (since, until or None)}: the key's own --window, else --since/--until, else none (its gates FAIL: no window)."""
    out = {}
    for k in keys:
        if k in given:
            out[k] = given[k]
        elif since is not None:
            out[k] = (since, until)
    return out


def plane_window(windows, now):
    """The union of the keys' windows: from the earliest SINCE to the latest UNTIL (now for a key routed now)."""
    if not windows:
        return None
    return min(w[0] for w in windows.values()), max(w[1] or now for w in windows.values())


# ---------------------------------------------------------------------------------------------------------------------------------
# Gate 1: end to end per shard, from gate.py's rows.
# ---------------------------------------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class KeyRun:
    """What gate.py read for a key: its rows, its legs (Obs) and the REST jobs behind them, its ceiling, its exit, and why it did not run."""
    key: str
    rows: list = dataclasses.field(default_factory=list)
    S: list = dataclasses.field(default_factory=list)
    B: list = dataclasses.field(default_factory=list)
    jobs: dict = dataclasses.field(default_factory=dict)
    ceiling: "float | None" = None
    code: "int | None" = None
    error: str = ""
    out: str = ""

    def sizes(self):
        return sorted({G.leg_size(o) for o in self.S if G.leg_size(o)}, key=vcpus)


def e2e_rows(run):
    """The two end-to-end rows of a key: a split's own, from the gate; a plain key's, from the same functions over its two windows' legs."""
    by = {r.name: r for r in run.rows}
    if G.E2E_ROW in by and G.E2E_TAIL_ROW in by:
        return by[G.E2E_ROW], by[G.E2E_TAIL_ROW], ""
    return (G.e2e_row(run.S, run.B, run.ceiling), G.e2e_tail_row(run.S, run.B, run.ceiling),
            "not a split: superci's window against Blacksmith's 24 h before it")


def runs_n(run):
    s = len({o.run_id for o in run.S if not o.cancelled})
    b = len({o.run_id for o in run.B if not o.cancelled})
    return f"{s} superci / {b} Blacksmith runs"


def e2e_gates(run):
    """Gate 1 for a key: PASS only where the gate's row PASSes; its NOISE is FAIL (not judged), with the gate's own note."""
    scope = f"key {run.key}"
    if run.error:
        return [not_read(g, scope, run.error) for g in ("e2e median", "e2e tail")]
    med, tail, how = e2e_rows(run)
    out = []
    for g, r in (("e2e median", med), ("e2e tail", tail)):
        said = "" if r.status == G.PASS else f"{'not judged' if r.status == G.NOISE else 'the gate FAILs it'}: {r.note}"
        note = "; ".join(x for x in (said, how) if x)
        out.append(Gate(g, scope, r.value, r.threshold, runs_n(run), PASS if r.status == G.PASS else FAIL, note, tuple(r.detail[:4])))
    return out


def failures_gate(run):
    """Reliability per key: superci's job failure rate no worse than Blacksmith's for the same key, from the gate's own `failures (superci)` row over the
    legs the e2e rows read. A split is judged on its two halves: Fisher's exact test, by runs (one broken PR fails many legs of one run), that superci's half
    fails more than Blacksmith's, at FALSE_ROLLBACK_RATE, a failure Blacksmith also has on the same commit excused. A plain key is judged against
    Blacksmith's run failure rate over the 24 h before its window: the binomial bound at FALSE_ROLLBACK_RATE. Both are held to e2e's run floor: under
    MIN_SHARD_RUNS runs on a side the gate is not judged (FAIL), as an e2e row of too few runs is. (The gate's own row passes a split whose Blacksmith half
    is under MIN_RUNS on its floor of one failed run; ready.py counts that as too few runs to judge.)"""
    scope = f"key {run.key}"
    if run.error:
        return not_read("failures", scope, run.error)
    row = {r.name: r for r in run.rows}.get(FAILURES_ROW)
    if row is None:
        return not_read("failures", scope, f"the gate printed no `{FAILURES_ROW}` row")
    ns, nb = (len({o.run_id for o in h if not o.cancelled}) for h in (run.S, run.B))
    if min(ns, nb) < G.MIN_SHARD_RUNS:
        return Gate("failures", scope, row.value, row.threshold, runs_n(run), FAIL,
                    f"not judged: {ns} superci and {nb} Blacksmith runs, under {G.MIN_SHARD_RUNS} on a side (e2e's run floor)", tuple(row.detail[:3]))
    ok = row.status == G.PASS
    return Gate("failures", scope, row.value, row.threshold, runs_n(run), PASS if ok else FAIL, "" if ok else f"the gate FAILs it: {row.note}".rstrip(": "),
                tuple(row.detail[:3]))


def target_of(key, a):
    """(keymap target, None) or (None, why): the key's own workflow, job and leg name, as canaryd gives them to canary.sh."""
    return keymap.resolve(key, keymap.load(a.keymap))


def run_key(key, window, a, outdir):
    """gate.py job for one key, in this process: its stdout to <outdir>/gate-<key>.txt, its rows, legs and jobs kept (gate.evaluate_job and gate.is_obs
    wrapped, as typetrial.py does). A refusal, a crash or the read floor is the KeyRun's error; a key keymap.py does not resolve reads nothing.

    Its GitHub reads are the canary's (BUDGET.md): the key's own workflow (keymap.py), at most the last a.window_hours of its window (canaryd's
    WINDOW_HOURS), and for a window still running the shared listing of that workflow for this ready run (gate.py --share-tick a.tick): one listing
    of each workflow and one read of each finished run's jobs in a.cache, whatever the number of keys, and none of either when a.cache is
    canaryd's GATE_CACHE and its ticks have read them. A window that has ended is listed once and kept (runs_of caches it). The gate also keeps
    the floor itself (--min-remaining)."""
    job, _, pct = key.partition("@")
    since, until = window
    run = KeyRun(key)
    target, why = target_of(key, a)
    if target is None:
        run.error = f"keymap.py does not resolve it, so its runs are unknown: {why}"
        return run
    argv = ["--profile", a.profile, "--cache", a.cache] + (["--personal-token"] if a.personal_token else []) + [
        "job", target["job"], *keymap.gate_args(target), "--branch-glob", "*", "--since", T.iso(since),
        "--min-remaining", str(SR.MIN_REMAINING)] + (["--until", T.iso(until)] if until else ["--share-tick", str(int(getattr(a, "tick", 0) or time.time()))]) + (
        ["--window-hours", f"{a.window_hours:g}"] if a.window_hours else []) + (
        ["--split", pct] if pct else ["--baseline-until", T.iso(since)]) + (["--limits", a.limits] if a.limits else [])
    real_eval, real_obs = G.evaluate_job, G.is_obs

    def evaluate(S, B, ceiling, unexplained, *args, **kw):
        rows = real_eval(S, B, ceiling, unexplained, *args, **kw)
        run.rows, run.S, run.B, run.ceiling = rows, list(S), list(B), ceiling
        return rows

    def is_obs(j, r, record_wall=False):
        o = real_obs(j, r, record_wall)
        if o is not None:
            run.jobs[o.job_id] = j
        return o

    G.evaluate_job, G.is_obs = evaluate, is_obs
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            run.code = G.main(argv)
    except SR.ReadFloor as e:
        run.error = f"the gate stopped at the GitHub read floor ({e})"
    except SystemExit as e:
        run.code = e.code if isinstance(e.code, int) else 2
        said = e.code if isinstance(e.code, str) else next(iter(buf.getvalue().strip().splitlines()[-1:]), "")
        run.error = f"the gate refused or stopped (exit {run.code}): {T.apptoken._clean(str(said))[:200]}"
    except Exception as e:  # a crash of the gate is a gate with no verdict, said aloud
        run.error = f"the gate crashed: {type(e).__name__}: {str(e)[:200]}"
    finally:
        G.evaluate_job, G.is_obs = real_eval, real_obs
    run.out = os.path.join(outdir, f"gate-{re.sub(r'[^A-Za-z0-9._-]', '_', key)}.txt")
    with open(run.out, "w") as fh:
        fh.write(f"gate.py {' '.join(argv)}\n\n" + buf.getvalue())
    if not run.error and not run.rows:
        run.error = f"the gate printed no rows (exit {run.code}; {run.out})"
    return run


# ---------------------------------------------------------------------------------------------------------------------------------
# Gate 2: stalls per superci region.
# ---------------------------------------------------------------------------------------------------------------------------------

def stall_gates(decisions, regions=REGIONS):
    """decisions: {region: stallrep.bucket_decision of superci <region> against Blacksmith} under the 20 s rule."""
    out = []
    th = f"Fisher one-sided p > {G.FALSE_ROLLBACK_RATE:g} that the region's run units stall more than Blacksmith Linux's (FAIL needs >= {SR.MIN_STALLED_UNITS} stalled superci units)"
    for r in regions:
        verdict, p, ak, an, bk, bn, fams = decisions[r]
        value = f"{ak}/{an} superci units stalled vs Blacksmith {bk}/{bn}, p {p:.3g}"
        note = f"families both ran: {', '.join(fams) or 'none'}"
        if verdict == "NOISE":
            note = f"not judged: under {SR.MIN_UNITS} units on a side; " + note
        out.append(Gate("stalls", f"region {r}", value, th, f"{an} + {bn} units", PASS if verdict == "PASS" else FAIL, note))
    return out


# ---------------------------------------------------------------------------------------------------------------------------------
# Gates 3 to 5: per size.
# ---------------------------------------------------------------------------------------------------------------------------------

def fallback_gate(size, fallbacks, resumes, gating=True):
    """Gate 3: non-ICE fallbacks over the draws that resumed or fell back, at most FALLBACK_SHARE; not judged under MIN_DRAWS draws."""
    draws = resumes + fallbacks
    th = f"<= {100 * FALLBACK_SHARE:g}% of draws (a fallback is a cold boot; the tail row judges the p90)"
    value = f"{fallbacks:g} of {draws:g} draws = {100 * fallbacks / draws:.1f}%" if draws else f"{fallbacks:g} of 0 draws"
    if draws < MIN_DRAWS:
        return Gate("fallbacks", f"size {size}", value, th, f"{draws:g} draws", FAIL, f"not judged: under {MIN_DRAWS} draws in the window", gating=gating)
    return Gate("fallbacks", f"size {size}", value, th, f"{draws:g} draws", PASS if fallbacks <= FALLBACK_SHARE * draws else FAIL, gating=gating)


def queue_gate(size, runs, gating=True):
    """Gate 4: superci's queue p90 of the size's legs against Blacksmith's p90 + QUEUE_P90_SLACK_S, from the key runs' legs pooled."""
    S = [o for r in runs for o in r.S if G.leg_size(o) == size]
    B = [o for r in runs for o in r.B if G.leg_size(o) == size]
    sq, bq = G.queue_sample(S), G.queue_sample(B)
    ns, nb = (len({o.run_id for o in h if not o.cancelled}) for h in (S, B))
    n = f"{len(sq)} superci / {len(bq)} Blacksmith legs ({ns} / {nb} runs)"
    if not sq or not bq:
        return Gate("queue p90", f"size {size}", "-", f"<= Blacksmith p90 + {G.QUEUE_P90_SLACK_S:g} s", n, FAIL,
                    f"not judged: no {'superci' if not sq else 'Blacksmith'} leg of {size} in the keys' windows", gating=gating)
    s90, b90 = T.q(sq, 90), T.q(bq, 90)
    th = f"<= Blacksmith p90 {b90:.1f} + {G.QUEUE_P90_SLACK_S:g} s = {b90 + G.QUEUE_P90_SLACK_S:.1f} s"
    if min(ns, nb) < G.CANARY_P90_RUNS:
        return Gate("queue p90", f"size {size}", f"{s90:.1f} s", th, n, FAIL, f"not judged: under {G.CANARY_P90_RUNS} runs on a side", gating=gating)
    return Gate("queue p90", f"size {size}", f"{s90:.1f} s", th, n, PASS if s90 <= b90 + G.QUEUE_P90_SLACK_S else FAIL, gating=gating)


def identity_gates(size, labeled, polled, gating=True):
    """Safety: identity headroom, and the target as a report. The identities that can take a job are the lower of those labeled for the size
    (IdentitiesLabeled) and those polling GitHub's broker (IdentitiesPolling over the hosts). The gate blocks under ROUTED_PEAK_LEGS[size]; the
    `identity target` row (REPORT_GATES) says how far the size is from IDENTITY_TARGET[size] and blocks nothing."""
    scope = f"size {size}"
    have = None if labeled is None or polled is None else min(labeled, polled)
    counts = "-" if have is None else f"{have:g} labeled and polling ({labeled:g} labeled, {polled:g} polling)"
    target = IDENTITY_TARGET.get(size)
    report = Gate("identity target", scope, counts, f"report-only: top up to {target} (the routed peak / 0.7, plus headroom)" if target else "report-only: no target",
                  "-" if have is None else f"{have:g}", INFO, "" if have is None or not target else f"{max(0, target - have):g} short of the target" if have < target else "at or over the target",
                  gating=gating)
    peak = ROUTED_PEAK_LEGS.get(size)
    if peak is None:
        return [dataclasses.replace(not_read("identities", scope, f"no measured routed peak for {size} (ROUTED_PEAK_LEGS)"), gating=gating), report]
    th = f">= {peak}: the routed keys' measured peak concurrent legs of {size} (ROUTED_PEAK_LEGS)"
    if have is None:
        return [Gate("identities", scope, "-", th, "-", FAIL, f"not read: no {'IdentitiesLabeled' if labeled is None else 'IdentitiesPolling'} in the last 10 minutes",
                     gating=gating), report]
    ok = have >= peak
    return [Gate("identities", scope, counts, th, f"{have:g}", PASS if ok else FAIL,
                 "" if ok else f"{size} holds {have:g} identities labeled and polling, needs {peak} (its routed keys' peak legs): {peak - have:g} short", gating=gating), report]


def survival(lag, minutes):
    """P(a draw is still out of the reserve `minutes` after it): 1 until the lag distribution starts, 0 past its end."""
    top = max(lag)
    return 0.0 if minutes >= top else 1.0 - lag[max(0, minutes)]


def wave_need(handoffs, lag=WAVE_LAG):
    """(need, minute of the peak): the most draws not yet replaced at once, plus one so a sleeper is still asleep. `handoffs` is {minute: hand-offs}."""
    if not handoffs:
        return 1, None
    top = max(lag)
    best, at = 0.0, None
    for m in range(min(handoffs), max(handoffs) + 1):
        out = sum(handoffs.get(k, 0) * survival(lag, m - k) for k in range(m - top, m + 1))
        if out > best:
            best, at = out, m
    return math.ceil(best) + 1, at


def reserve_gate(size, drawable, derived, at, days, measured=NEED_MEASURED, gating=True):
    """Gate 5: the size's drawable sleepers now against its wave need, the larger of a measured one and the one derived from the records."""
    pinned = measured.get(size)
    need = max(derived, pinned[0] if pinned else 0)
    how = f"derived {derived} from {days:g} d of job.record hand-offs a minute" + (f" (peak at {T.iso(at * 60)})" if at is not None else "")
    if pinned:
        how += f"; measured {pinned[0]} ({pinned[1]})"
    th = f">= the wave need {need}"
    if drawable is None:
        return Gate("reserve", f"size {size}", "-", th, "-", FAIL, "not read: no DrawableMachines in the last 10 minutes (no hibernated pool, or the listener is down); " + how, gating=gating)
    return Gate("reserve", f"size {size}", f"{drawable:g} drawable", th, "the last minute", PASS if drawable >= need else FAIL, how, gating=gating)


# ---------------------------------------------------------------------------------------------------------------------------------
# Gate 6: on-demand vCPU quota per region.
# ---------------------------------------------------------------------------------------------------------------------------------

def peak_concurrent(jobs):
    """The most of the jobs running at once (started to completed)."""
    edges = []
    for j in jobs:
        a, b = T.ts(j.get("started_at")), T.ts(j.get("completed_at"))
        if a is not None and b is not None and b > a:
            edges += [(a, 1), (b, -1)]
    best = cur = 0
    for _, d in sorted(edges, key=lambda e: (e[0], e[1])):
        cur += d
        best = max(best, cur)
    return best


def key_added_vcpus(run):
    """(vCPUs a key adds at full routing, how): a split key's Blacksmith half at its most legs at once, each leg at its size's vCPUs. A plain key
    ran every leg on superci in its window: 0."""
    if "@" not in run.key:
        return 0, "plain key: all its legs were on superci in its window"
    by = collections.defaultdict(list)
    for o in run.B:
        j = run.jobs.get(o.job_id)
        if j is not None and not o.cancelled:
            by[G.leg_size(o)].append(j)
    parts = {size: peak_concurrent(js) for size, js in by.items()}
    total = sum(n * vcpus(size) for size, n in parts.items())
    return total, ", ".join(f"{n} {size or 'unsized'} legs at once" for size, n in sorted(parts.items())) or "no Blacksmith leg"


def quota_gate(region, quota, peak, added, how):
    th = f"peak in use + the keys' {added:g} <= the quota"
    if quota is None or peak is None:
        return Gate("quota", f"region {region}", "-", th, "-", FAIL, f"not read: {'the quota' if quota is None else 'the vCPUs in use'}; keys add {added:g} ({how})")
    total = peak + added
    return Gate("quota", f"region {region}", f"peak {peak:g} + keys {added:g} = {total:g} of {quota:g} vCPU ({QUOTA_CODE})", th, "five-minute maxima",
                PASS if total <= quota else FAIL, f"keys add: {how}")


# ---------------------------------------------------------------------------------------------------------------------------------
# Gate 7: the canary on the host.
# ---------------------------------------------------------------------------------------------------------------------------------

def canary_gate(state, now, where, timers=None):
    """Gate 7 from canaryd's state (None: there is none) and, on the listener, {timer: systemctl is-active} (None elsewhere)."""
    th = f"observe and a tick within {FRESH} s (or a tick running), the probe ok, no listed key with a no-check streak" + (", both timers active" if timers is not None else "")
    if state is None:
        return Gate("canary", "plane", "-", th, "-", FAIL, f"canary not on the host: no canaryd state ({where})")
    bad, seen = [], []
    jobs, ticked, probe = state.get("jobs") or {}, state.get("ticked") or {}, state.get("probe") or {}
    ago = lambda t: now - T.ts(t) if t else None
    obs = ago(jobs.get("at"))
    if obs is None or obs > FRESH:
        bad.append(f"observe last read SUPERCI_JOBS {'never' if obs is None else f'{obs:.0f} s ago'}")
    if state.get("observe_error"):
        bad.append(f"observe failing: {str(state['observe_error'].get('why'))[:120]}")
    began = ago(ticked.get("at"))
    running = bool(ticked.get("at")) and not ticked.get("done")
    if began is None or not (began <= FRESH or (running and began <= TICK_TIMEOUT)):
        bad.append(f"the last tick began {'never' if began is None else f'{began:.0f} s ago'}" + (" and has not ended" if running else ""))
    if probe and not probe.get("ok"):
        bad.append(f"the probe failed: {probe.get('text', '')[:120]}")
    streak = sorted(f"{k} ({v['nocheck']})" for k, v in (state.get("keys") or {}).items() if v.get("listed") and v.get("nocheck"))
    if streak:
        bad.append(f"ticks with no check: {', '.join(streak)}")
    if timers is not None:
        bad += [f"{u} is {s or 'unknown'}" for u, s in sorted(timers.items()) if s != "active"]
        seen.append("timers active")
    else:
        seen.append("timers inferred from a fresh observe and tick (not on the listener)")
    listed = sum(1 for v in (state.get("keys") or {}).values() if v.get("listed"))
    value = (f"observe {'never' if obs is None else f'{obs:.0f} s'} ago, tick began {'never' if began is None else f'{began:.0f} s'} ago"
             + (" (running)" if running else "") + f", {len(streak)} no-check streaks, probe {'ok' if probe.get('ok') else 'failed' if probe else 'not run'}")
    return Gate("canary", "plane", value, th, f"{listed} listed keys", FAIL if bad else PASS, "; ".join(bad) if bad else "; ".join(seen) + f" ({where})")


def cap_gate(state, now, where):
    """Safety: the capped rollback (#131) is proven. canaryd's observe first reads the listener's /state and keeps what it saw as `cap_check`; at the spend
    cap it sends every listed key back. Proven means both: the last observe read /state (cap_check with no error), and that path is known to act, either a
    real capped rollback is recorded (`cap_rollback`) or canaryd's ready run recorded a pass of `canaryd.py observe --dry-run --listener-state <a copy of
    the live /state with spend.capped true>` (`cap_proof`) within CAP_PROOF_FRESH."""
    th = (f"the last observe read the listener's /state, and a capped dry run passed within {CAP_PROOF_FRESH // 3600} h (canaryd.py ready records it) "
          "or a real capped rollback is recorded")
    if state is None:
        return Gate("capped rollback", "plane", "-", th, "-", FAIL, f"canary not on the host: no canaryd state ({where})")
    check, proof, real = state.get("cap_check"), state.get("cap_proof"), state.get("cap_rollback")
    bad = []
    if not check:
        bad.append("no cap_check: observe has not run the spend-cap check")
    elif check.get("error"):
        bad.append(f"the last observe could not read the listener's /state: {str(check['error'])[:160]}")
    age = now - T.ts(proof["at"]) if proof and proof.get("at") else None
    fresh = bool(proof and proof.get("ok")) and age is not None and age <= CAP_PROOF_FRESH
    if not (fresh or real):
        why = ("no capped dry run recorded" if not proof else f"the last capped dry run failed: {str(proof.get('text'))[:160]}" if not proof.get("ok")
               else f"the last capped dry run passed {age / 3600:.1f} h ago, over {CAP_PROOF_FRESH // 3600} h")
        bad.append(why + ", and no real capped rollback is recorded")
    value = (f"cap_check {'none' if not check else 'unread' if check.get('error') else 'read'}"
             + (f", dry run {'passed' if proof.get('ok') else 'failed'} {age / 3600:.1f} h ago" if proof and age is not None else ", no dry run")
             + (f", real rollback at {real.get('at')}" if real else ""))
    return Gate("capped rollback", "plane", value, th, "-", FAIL if bad else PASS, "; ".join(bad) if bad else (proof or {}).get("text", "")[:200])


def read_canary_state(a):
    """(state or None, where it was read): the listener's own file when there is one, else the S3 copy (--canary-state names either)."""
    src = a.canary_state or (CANARY_FILE if os.path.exists(CANARY_FILE) else CANARY_S3)
    if not src.startswith("s3://"):
        try:
            with open(src) as fh:
                return json.load(fh), src
        except FileNotFoundError:
            return None, f"{src} does not exist"
    # --only-show-errors, as canaryd's own reads (#123): --quiet silences the CLI's errors too, and S3's 404 is told from a refusal by that text.
    p = subprocess.run(["aws", "--profile", a.profile, "s3", "cp", "--only-show-errors", src, "-"], capture_output=True, text=True, timeout=60)
    if p.returncode:
        if ABSENT.search(p.stderr):
            return None, f"{src} does not exist"
        raise RuntimeError(f"{src}: {p.stderr.strip()[:200] or 'aws s3 cp failed and said nothing'}")
    return json.loads(p.stdout), src


ABSENT = re.compile(r"\(404\)|NoSuchKey|Not Found|does not exist")  # canaryd.absent's rule


def timer_states(on_host):
    if not on_host:
        return None
    return {u: subprocess.run(["systemctl", "is-active", u], capture_output=True, text=True).stdout.strip() for u in CANARY_TIMERS}


# ---------------------------------------------------------------------------------------------------------------------------------
# Gate 8: the 7-day cost line.
# ---------------------------------------------------------------------------------------------------------------------------------

def cost_gate(out, days=7):
    """The cost line from costline.compute's answer, report-only (REPORT_GATES): the rolling window's TOTAL list-priced $/job, with Blacksmith's billed $/job
    for the same jobs beside it, each set's line and the last 24 h's split. It never makes a key or the plane NOT READY."""
    import costline as C
    th = "report-only: never holds a key (the listener's spend caps are the runaway guard)"
    w = (out.get("windows") or {}).get(f"{days}d")
    if not w or not w["total"].get("jobs"):
        return Gate("cost", "plane", "-", th, "0 jobs", INFO, "not read: no job served in the window")
    t = w["total"]
    value = (f"superci ${t['list_priced_usd']:.2f} / {t['jobs']} jobs = ${t['list_per_job']:.4f}/job vs Blacksmith ${t['blacksmith_usd']:.2f} = "
             f"${t['blacksmith_per_job']:.4f}/job ({t['list_ratio']:.2f}x)")
    detail = [x for x in (C.fmt(r, f"{s} {days}d") for s, r in sorted(w["sets"].items())) if x]
    for name, sp in sorted(((out.get("split") or {}).get("window") or {}).items(), key=lambda kv: (kv[0] == "TOTAL", kv[0])):
        line = C.split_line("last 24 h", name, sp)
        if line:
            detail.append(line)
    detail += [f"note: {n}" for n in out.get("notes") or []]
    return Gate("cost", "plane", value, th, f"{t['jobs']} jobs, {w['lo']} to {w['hi']}", INFO,
                f"listener-priced {t['ratio']:.2f}x" if t.get("ratio") is not None else "", tuple(detail))


def read_cost(a):
    import costline as C
    args = C.build_parser().parse_args(["--days", "7", "--window", T.iso(time.time() - 86400), T.iso(time.time() - 300)])
    out, _ = C.compute(args, T)
    return out


# ---------------------------------------------------------------------------------------------------------------------------------
# AWS reads (read-only, --profile ci-runners; main's account() has checked the account before any of them).
# ---------------------------------------------------------------------------------------------------------------------------------

def cw_points(profile, region, namespace, name, dims, lo, hi, stat, period):
    """[(epoch, value)] of one metric, in calls of at most 1,440 datapoints."""
    out, step = [], 1440 * period
    for t in range(int(lo), int(hi), step):
        d = T.aws(profile, "cloudwatch", "get-metric-statistics", "--region", region, "--namespace", namespace, "--metric-name", name,
                  "--start-time", T.iso(t), "--end-time", T.iso(min(int(hi), t + step)), "--period", str(period), "--statistics", stat,
                  "--dimensions", *[f"Name={k},Value={v}" for k, v in dims])
        out += [(T.ts(p["Timestamp"]), p[stat]) for p in d.get("Datapoints", [])]
    return sorted(out)


def set_of(size):
    return f"superci-{size}"


def read_fallbacks(profile, size, lo, hi):
    pts = lambda name: sum(v for _, v in cw_points(profile, G.CW_REGION, G.NAMESPACE, name, [("Set", set_of(size))], lo, hi, "Sum", 3600))
    return pts("ResumeFallbacks"), pts("Resumes")


def read_identities(profile, size, now):
    """(labeled, polling) of a size at the last minute of the last 10 (each a Minimum, as identity-starved reads them; polling summed over IDENTITY_AZS),
    None for a count with no datapoint."""
    labeled = cw_points(profile, G.CW_REGION, G.NAMESPACE, "IdentitiesLabeled", [("Set", set_of(size))], now - 600, now, "Minimum", 60)
    polls = [cw_points(profile, G.CW_REGION, G.NAMESPACE, "IdentitiesPolling", [("Set", set_of(size)), ("AZ", az)], now - 600, now, "Minimum", 60)
             for az in IDENTITY_AZS]
    return (labeled[-1][1] if labeled else None), (sum(p[-1][1] for p in polls if p) if any(polls) else None)


def read_drawable(profile, size, now):
    pts = cw_points(profile, G.CW_REGION, G.NAMESPACE, "DrawableMachines", [("Set", set_of(size))], now - 600, now, "Maximum", 60)
    return pts[-1][1] if pts else None


def read_handoffs(profile, size, lo, hi):
    """{minute: jobs that began in it} of the size's job.records: a record's t_ms is its finish, so a job began at t_ms - wall_ms (one job a machine, so
    a begun job is a hand-off). Logs Insights, one row a minute."""
    q = (f'filter msg = "tl" and ev = "job.record" and wall_ms > 0 and set = "{set_of(size)}" '
         '| fields floor((t_ms - wall_ms) / 60000) as m | stats count(*) as n by m')
    out = collections.Counter()
    for r in T.insights(profile, G.CW_REGION, T.LISTENER_GROUP, q, lo, hi):
        try:
            out[int(float(r["m"]))] += int(float(r["n"]))
        except (KeyError, ValueError):
            continue
    return dict(out)


def read_quota(profile, region):
    d = T.aws(profile, "service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", QUOTA_CODE, "--region", region)
    return float(d["Quota"]["Value"])


def read_vcpu_peak(profile, region, lo, hi):
    pts = cw_points(profile, region, "AWS/Usage", "ResourceCount", [("Service", "EC2"), ("Type", "Resource"), ("Resource", "vCPU"), ("Class", "Standard/OnDemand")],
                    lo, hi, "Maximum", 300)
    return max(v for _, v in pts) if pts else None


# ---------------------------------------------------------------------------------------------------------------------------------
# The verdict.
# ---------------------------------------------------------------------------------------------------------------------------------

def key_failures(key, sizes, gates):
    """The failing gates that block a key: its own, its sizes', every region's and the plane's, but no report-only gate (REPORT_GATES). A size it did not
    run on blocks nothing; a key whose sizes are unknown (its gate did not run) is blocked by every size's."""
    mine = {f"key {key}", "plane"} | {f"size {s}" for s in sizes}
    return [g for g in gates if g.status != PASS and g.blocks and (g.scope in mine or g.scope.startswith("region ") or (not sizes and g.scope.startswith("size ")))]


def verdict(keys, key_sizes, gates):
    """(ready, {key: its failing gates}, lines): READY only when no key has a failing blocking gate. Report-only gates (REPORT_GATES) are never named."""
    blocked = {k: key_failures(k, key_sizes.get(k) or (), gates) for k in keys}
    lines = [f"key {k}: " + ("ready" if not f else "not ready (" + ", ".join(f"{g.gate} {g.scope}" for g in f) + ")") for k, f in blocked.items()]
    failing = list(dict.fromkeys(f"{g.gate} {g.scope}" for f in blocked.values() for g in f))
    lines.append("READY" if not failing else "NOT READY (" + "; ".join(failing) + ")")
    return not failing, blocked, lines


def render(gates):
    w = max([len(g.gate) for g in gates] + [4])
    sw = max([len(g.scope) for g in gates] + [5])
    out = []
    for g in gates:
        out.append(f"{g.status if g.blocks else INFO:4}  {g.gate:{w}}  {g.scope:{sw}}  {g.value}   vs {g.threshold}   n={g.n}" + (f"   [{g.note}]" if g.note else "")
                   + ("" if g.gating else "   (no key runs on this size: reported, gates nothing)")
                   + ("" if g.blocks or g.status == INFO else f"   (report-only: {g.status})"))
        out += [f"        {d}" for d in g.detail]
    return out


def size_gates(sizes, key_sizes, runs, a, plane, now, readers):
    """The per-size gates: fallbacks, queue p90, reserve (report-only) and identities (a size no key ran on is printed, not gating)."""
    used = {s for ss in key_sizes.values() for s in ss}
    out = []
    lo, hi = plane
    for size in sizes:
        gating = size in used or not used  # no key's size known (every gate run failed): every size gates
        try:
            f, r = readers["fallbacks"](a.profile, size, lo, hi)
            out.append(fallback_gate(size, f, r, gating))
        except (Exception, SystemExit) as e:
            out.append(dataclasses.replace(not_read("fallbacks", f"size {size}", f"{type(e).__name__}: {str(e)[:160]}"), gating=gating))
        out.append(queue_gate(size, runs, gating))
        try:
            derived, at = wave_need(readers["handoffs"](a.profile, size, now - a.need_days * 86400, now))
            out.append(reserve_gate(size, readers["drawable"](a.profile, size, now), derived, at, a.need_days, gating=gating))
        except (Exception, SystemExit) as e:
            out.append(dataclasses.replace(not_read("reserve", f"size {size}", f"{type(e).__name__}: {str(e)[:160]}"), gating=gating))
        try:
            out += identity_gates(size, *readers["identities"](a.profile, size, now), gating=gating)
        except (Exception, SystemExit) as e:
            out.append(dataclasses.replace(not_read("identities", f"size {size}", f"{type(e).__name__}: {str(e)[:160]}"), gating=gating))
    return out


READERS = {"fallbacks": read_fallbacks, "drawable": read_drawable, "handoffs": read_handoffs, "quota": read_quota, "vcpu_peak": read_vcpu_peak,
           "identities": read_identities, "canary": read_canary_state, "timers": timer_states, "cost": read_cost}


def judge(a, keys, windows, now, readers=None, run_key_fn=None, stall_fn=None, outdir=".", gh=None):
    """Every gate's rows, in order, and the key runs. The readers are the AWS reads (replaced in the tests); run_key_fn and stall_fn are the GitHub ones,
    and `gh` the guarded stallrep.GitHub the stall round reads with."""
    readers = readers or READERS
    gates, runs = [], []
    for k in keys:
        if k not in windows:
            gates += [not_read(g, f"key {k}", "no window: pass --window KEY=SINCE[..UNTIL] (its last routed window, or a canary window) or --since") for g in ("e2e median", "e2e tail", "failures")]
            continue
        r = (run_key_fn or run_key)(k, windows[k], a, outdir)
        runs.append(r)
        gates += e2e_gates(r) + [failures_gate(r)]
    key_sizes = {r.key: r.sizes() for r in runs}
    plane = plane_window(windows, now)
    regions = [x for x in a.regions.split(",") if x]
    if plane is None:
        gates += [not_read("stalls", f"region {r}", "no key has a window") for r in regions]
    else:
        try:
            workflows = sorted({wf for t in (target_of(k, a)[0] for k in keys) if t for wf in keymap.workflows(t)})
            decisions = stall_fn(a, plane, regions) if stall_fn else stall_round(a, plane, regions, gh, workflows)
            gates += stall_gates(decisions, regions)
        except SR.ReadFloor as e:
            gates += [not_read("stalls", f"region {r}", f"stopped at the GitHub read floor ({e})") for r in regions]
        except (Exception, SystemExit) as e:
            gates += [not_read("stalls", f"region {r}", f"{type(e).__name__}: {str(e)[:160]}") for r in regions]
    sizes = list(dict.fromkeys([s for s in a.sizes.split(",") if s] + [s for ss in key_sizes.values() for s in ss]))
    if plane is not None:
        gates += size_gates(sizes, key_sizes, runs, a, plane, now, readers)
    added, how = 0, []
    for r in runs:
        v, h = key_added_vcpus(r)
        added += v
        how.append(f"{r.key} {v} ({h})")
    if any(r.error for r in runs):
        how.append("keys whose gate did not run add nothing known: " + ", ".join(r.key for r in runs if r.error))
    lo = min([now - 7 * 86400] + ([plane[0]] if plane else []))
    for region in regions:
        try:
            q, peak = readers["quota"](a.profile, region), readers["vcpu_peak"](a.profile, region, lo, now)
            g = quota_gate(region, q, peak, added, "; ".join(how) or "no key")
            if any(r.error for r in runs):
                g = dataclasses.replace(g, status=FAIL, note=g.note + "; FAIL: a key's legs were not read, so what it adds is unknown")
            gates.append(g)
        except (Exception, SystemExit) as e:
            gates.append(not_read("quota", f"region {region}", f"{type(e).__name__}: {str(e)[:160]}"))
    try:
        state, where = readers["canary"](a)
        gates.append(canary_gate(state, now, where, readers["timers"](where == CANARY_FILE)))
        gates.append(cap_gate(state, now, where))
    except (Exception, SystemExit) as e:
        gates += [not_read(g, "plane", f"{type(e).__name__}: {str(e)[:160]}") for g in ("canary", "capped rollback")]
    try:
        gates.append(cost_gate(readers["cost"](a)))
    except (Exception, SystemExit) as e:
        gates.append(dataclasses.replace(not_read("cost", "plane", f"{type(e).__name__}: {str(e)[:160]}"), status=INFO))
    return gates, runs, key_sizes


def read_plan(a, keys, windows, client, now):
    """What judging the keys will read from GitHub, worked out before a run's jobs are read: [(workflow, finished runs in the window, of them not in the
    cache, the reads those take)]. The listing is the shared one of this run (gate.listed_runs for a.tick, or runs_of for a window that has ended, which
    caches it), so the gate checks make no listing of their own afterwards; a run's jobs are read once, so a run already in a.cache costs nothing (on
    the listener, canaryd's GATE_CACHE, which its ticks fill for the same window), and one that is not costs readmodel.RATES' pages a run (1 for a
    workflow it does not list). A key keymap.py does not resolve reads nothing."""
    spans = {}
    for k in keys:
        target, w = target_of(k, a)[0], windows.get(k)
        if target is None or w is None:
            continue
        hi = w[1] or now
        lo = max(w[0], hi - 3600 * a.window_hours) if a.window_hours else w[0]
        for wf in keymap.workflows(target):  # a key whose legs are in several workflows' runs reads each of them
            old = spans.get((wf, w[1] is None))
            spans[(wf, w[1] is None)] = (min(lo, old[0]), max(hi, old[1])) if old else (lo, hi)
    out = []
    for (wf, live), (lo, hi) in sorted(spans.items()):
        runs = G.listed_runs(client, a.cache, wf, lo, hi, a.tick) if live else G.runs_of(client, wf, lo, hi)
        done = [r for r in runs if r.get("status") == "completed"]
        cold = [r for r in done if not os.path.exists(os.path.join(a.cache, hashlib.sha1(f"gh:{client.repo}actions/runs/{r['id']}/jobs:all".encode()).hexdigest() + ".json"))]
        out.append((wf, len(done), len(cold), len(cold) * readmodel.RATES.get(wf, (0, 1))[1]))
    return out


def stall_round(a, plane, regions, gh, workflows):
    """The 20 s rule's decision for each region over the plane window (its last a.window_hours), over the keys' own workflows, read with `gh`: guarded
    (the gate's reads and these share the floor), and sharing the gate's listing of each workflow and its jobs reads (stallrep.GitHub share_tick), so
    the round adds only the logs of slow setup steps."""
    lo = max(plane[0], plane[1] - 3600 * a.window_hours) if a.window_hours else plane[0]
    r = SR.collect(gh, a.profile, lo, plane[1], tuple(workflows), None, a.stall_state)
    return r.regions(regions)


def build_parser():
    p = argparse.ArgumentParser(prog="ready", description=__doc__.split("\n")[0])
    p.add_argument("--keys", required=True, help="SUPERCI_JOBS entries, comma-separated: test-go,mind-snapshot@50,verify-tools@50")
    p.add_argument("--window", action="append", default=[], metavar="KEY=SINCE[..UNTIL]", help="a key's window (its last routed one, or a canary window); repeatable")
    p.add_argument("--since", help="the window of every key without --window")
    p.add_argument("--until", help="its end (default: now, for keys routed now)")
    p.add_argument("--sizes", default=",".join(SIZES), help="sizes to report beside the keys' own (a size no key ran on gates nothing)")
    p.add_argument("--regions", default=",".join(REGIONS))
    p.add_argument("--need-days", type=float, default=NEED_DAYS, help="days of job.records the wave need is derived from")
    p.add_argument("--profile", default="ci-runners")
    p.add_argument("--keymap", default=keymap.KEYS, help="keys.json: each key's workflow, job and leg name (keymap.py; canaryd's CANARY_KEYS)")
    p.add_argument("--window-hours", type=float, default=float(os.environ.get("CANARY_WINDOW_HOURS", "24")),
                   help="judge at most the last this many hours of each key's window, as the canary does (canaryd's WINDOW_HOURS), so a run reads what the canary's ticks have cached")
    p.add_argument("--cache", default=os.path.expanduser("~/.cache/superci-timeline"), help="gate.py's cache of finished GitHub answers (shared with the stall round)")
    p.add_argument("--stall-state", default=os.path.expanduser("~/.cache/superci-stallrep"), help="stallrep's kept verdict per leg")
    p.add_argument("--out", default=None, help="directory for each key's gate output (default: a new one under the cache)")
    p.add_argument("--limits", help="a ci-limits.tsv to read instead of origin/main's (the gate's --limits)")
    p.add_argument("--canary-state", help=f"canaryd's state: a file, or an s3:// copy (default: {CANARY_FILE} when it exists, else {CANARY_S3})")
    p.add_argument("--json", help="also write every gate and the verdict to this file")
    p.add_argument("--personal-token", action="store_true", help="read GitHub on the shared personal token's budget, not the App's (announced)")
    return p


def main(argv=None, readers=None, run_key_fn=None, stall_fn=None, now=None):
    a = build_parser().parse_args(argv)
    keys = parse_keys(a.keys)
    given = {}
    for w in a.window:
        k, eq, span = w.partition("=")
        if not eq or k not in keys:
            raise SystemExit(f"refusing: --window {w!r} is not KEY=SINCE[..UNTIL] for a key of --keys")
        given[k] = parse_window(span)
    since, until = (parse_window(a.since + (f"..{a.until}" if a.until else "")) if a.since else (None, None))
    now = now or time.time()
    a.tick = int(now)  # this run's tick: every key of a workflow, and the stall round, share one listing of it (gate.py --share-tick)
    windows = windows_of(keys, given, since, until)
    outdir = a.out or os.path.join(a.cache, "ready-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)))
    os.makedirs(outdir, exist_ok=True)
    T.AUTH.personal = a.personal_token
    gh, guard = None, contextlib.nullcontext()
    if readers is None:  # live: the account first, then the App's token and its budget, before any gate reads
        try:
            account(a.profile)
        except SystemExit as e:
            print(f"ready: {e}", file=sys.stderr)
            return 2
        try:
            T.AUTH.require()
            gh = SR.GitHub(a.cache, share_tick=a.tick)
            gh.can_read()
        except (T.apptoken.AppTokenRefused, RuntimeError) as e:
            print(f"ready: no GitHub read: {str(e).splitlines()[0][:300]}", file=sys.stderr)
            return 2
        guard = gh.guarded()  # every GitHub read of this process from here on, the gate's included, keeps the 1,500 floor
        print(f"ready at {T.iso(now)}: keys {', '.join(keys)}; GitHub reads left on the App's token {gh.left} (floor {SR.MIN_REMAINING}); gate outputs in {outdir}")
        # The jobs a run needs, read once each, before any is read: a run that cannot finish above the floor spends nothing on them and says so,
        # rather than stopping at the floor with every key unjudged (Nov 29 11:34Z: two keys, 3,550 reads, no verdict).
        try:
            with guard:
                plan = read_plan(a, keys, windows, gh.client, now)
            left = gh.remaining()
        except (SR.ReadFloor, RuntimeError, SystemExit) as e:
            print(f"ready: the runs could not be listed: {str(e).splitlines()[0][:300]}", file=sys.stderr)
            return 2
        need = sum(p[3] for p in plan)
        said = "; ".join(f"{wf} {cold} of {done} finished runs to read ({n} reads)" for wf, done, cold, n in plan) or "no workflow"
        if need > left - SR.MIN_REMAINING:
            print(f"ready: refusing: judging these keys would read about {need} more from GitHub and {left - SR.MIN_REMAINING} are left above the floor of "
                  f"{SR.MIN_REMAINING} ({said}). Run it where the canary's cache holds these runs (canaryd.py ready, on the listener), with fewer "
                  f"--window-hours, or after the budget refills.", file=sys.stderr)
            return 2
        print(f"  reads planned: about {need} of the {left - SR.MIN_REMAINING} above the floor ({said})")
        guard = gh.guarded()
    for k in keys:
        w = windows.get(k)
        print(f"  {k}: " + (f"window {T.iso(w[0])} to {T.iso(w[1]) if w[1] else 'now'}" if w else "no window"))
    with guard:
        gates, runs, key_sizes = judge(a, keys, windows, now, readers, run_key_fn, stall_fn, outdir, gh)
    if gh is not None:
        print(f"GitHub: {gh.calls} reads this run, {gh.left} left at the last ask")
    ready, blocked, lines = verdict(keys, key_sizes, gates)
    print("\n".join(render(gates)))
    print()
    print("\n".join(lines))
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"at": T.iso(now), "keys": keys, "windows": {k: [T.iso(w[0]), T.iso(w[1]) if w[1] else None] for k, w in windows.items()},
                       "gates": [dataclasses.asdict(g) for g in gates], "ready": ready, "verdict": lines[-1],
                       "blocked": {k: [f"{g.gate} {g.scope}" for g in f] for k, f in blocked.items()}, "outputs": [r.out for r in runs],
                       "cost": next((f"{g.value} [{g.note}]" if g.note else g.value for g in gates if g.gate == "cost"), None)}, fh, indent=1)
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(T.apptoken.refuse_as_exit(main)())
