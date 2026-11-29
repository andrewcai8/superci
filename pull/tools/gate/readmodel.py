#!/usr/bin/env python3
"""readmodel: the canary's GitHub core reads an hour, for N keys checked every interval seconds, and the cadence canaryd keeps.

The App installation has 5,000 core reads an hour, shared with every session that reads through it, and the canary keeps at least
FLOOR of them (canary.sh before a check, gate.py's ReadBudget during one). What one hour of the canary reads, with gate.py --share-tick:

  observe        one read of SUPERCI_JOBS a minute (canaryd observe)                               60
  per check      canary.sh's read of SUPERCI_JOBS, and the job logs a failing test is named from   (1 + logs) x checks
                 (unit-tests and integration alone; a log is read once and cached)
  per workflow   one listing a tick: the total, then a page of 100 for the runs since the last     (1 + pages) x ticks
                 listing (less RUNS_OVERLAP_S, and since the oldest unfinished run)
                 each finished run's jobs, read once (pages of 100 jobs, all attempts) and cached  runs x pages
                 by every key of the workflow; a rerun's new attempt is read again
  ci-limits.tsv  once an hour                                                                       1

A workflow's jobs reads do not grow with its keys or with the cadence: a run is read once when it has ended. The cadence moves only the
listings and the per-check reads, so the cadence grows with N (cadence) mainly so a tick of N checks run one after another fits in it.

  python3 readmodel.py                   # the table BUDGET.md holds: 3, 30 and 120 keys at their cadence, at peak
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

BUDGET = 5000  # the installation's core reads an hour (timeline/apptoken.py)
FLOOR = 1500  # canary.sh and gate.py --min-remaining keep this many
EVERY = 900  # canaryd's EVERY: the cadence of a few keys
SPACING = 30  # seconds of cadence each listed key adds, past EVERY: 120 keys are each checked once an hour
OBSERVE = 60
LOG_READS = 10  # job logs a check of a key with failing-test names reads (new superci failures; the rest are cached)
LOG_KEYS = ("unit-tests", "integration")
RERUNS = 0.03  # attempts past the first, over runs (44 of 1,394 in the Nov 28 mind-snapshot window)
OVERLAP_S, PENDING_S = 900, 600  # gate.RUNS_OVERLAP_S, and how long a run is unfinished (lint-test-backend's critical path and queue)

# Peak runs an hour of each workflow with a 4cpu or 8cpu key, and the pages of 100 jobs a run's listing takes. lint-test-backend.yml's
# 222 is its busiest hour measured (2026-11-27 16Z, 572 runs in 15-18Z); a PR workflow with path filters runs on the share of merged
# commits that touch them (megpt-mono main, 2026-11-22 to 29, 3,525 commits); a push to main runs at PEAK_MERGES; a workflow only
# dispatched or scheduled is at its schedule, or 2 an hour. BUDGET.md derives each.
PEAK_PR = 222
PEAK_MERGES = 43  # 222 / 5.1 runs of lint-test-backend.yml for each commit merged (2,590 runs and 504 commits a day)
RATES = {  # workflow: (peak runs an hour, pages a run)
    "lint-test-backend.yml": (PEAK_PR, 3),  # up to 243 jobs a run
    "aurarn-ci.yml": (PEAK_PR, 1),
    "red-before.yml": (PEAK_PR, 1),
    "aura-code-ci.yml": (PEAK_PR * 0.921 + PEAK_MERGES, 1),
    "t3-environment-ci.yml": (PEAK_PR * 0.876 + PEAK_MERGES, 1),
    "verify.yml": (PEAK_PR * 0.950 + PEAK_MERGES, 1),
    "plain-world.yml": (PEAK_PR * 0.309, 1),
    "aurarn-patch-preview.yml": (PEAK_PR * 0.102, 1),
    "council-runner-ci.yml": (PEAK_PR * 0.019 + PEAK_MERGES, 1),
    "compile-connector-executor.yml": ((PEAK_PR + PEAK_MERGES) * 0.037, 1),
    "deploy-landing.yml": ((PEAK_PR + PEAK_MERGES) * 0.016 + 2, 1),
    "deploy-referral.yml": ((PEAK_PR + PEAK_MERGES) * 0.010 + 2, 1),
    "verify-android-owner.yml": (PEAK_PR * 0.006 + 2, 1),
    "bedrock-activation-preview.yml": (PEAK_PR * 0.003 + 2, 1),
    "browser-image-ci.yml": ((PEAK_PR + PEAK_MERGES) * 0.001 + 2, 1),
    "plain-world-bake.yml": (PEAK_MERGES * 0.636 + 2, 1),
    "acid-runtime.yml": (PEAK_MERGES * 0.126 + 4 + 2, 1),
    "deploy-t3-host.yml": (PEAK_MERGES * 0.113 + 2, 1),
    "testflight.yml": (PEAK_MERGES + 2, 1),
    "deploy-train.yml": (PEAK_MERGES + 3 + 10, 1),  # each merge, the 20-minute schedule, and workflow_run
    "deploy-infra.yml": (6, 1),  # dispatched by each roll
    "deploy-mind-worker.yml": (6, 1),
    "flightcontrol-shadow-build.yml": (6, 1),
    "codex-production.yml": (1 + 2, 1),
}
OTHER = (2, 1)  # dispatched or a daily schedule


def keys_by_workflow(keymap, sizes=(4, 8)):
    """{workflow: [key, ...]} of the keymap's resolved keys with a job of one of `sizes` vCPUs."""
    out = {}
    for key, t in sorted(keymap["keys"].items()):
        if "unresolved" not in t and set(t["sizes"]) & set(sizes):
            for wf in dict.fromkeys(l["workflow"] for l in t["legs"]) if t.get("legs") else [t["workflow"]]:  # each workflow a key's legs are in is listed for it
                out.setdefault(wf, []).append(key)
    return out


def cadence(n, every=EVERY, spacing=SPACING):
    """Seconds between two checks of a key when n keys are listed: EVERY for a few, then `spacing` more for each key."""
    return max(every, n * spacing)


def reads(by_workflow, interval):
    """{part: core reads an hour} of the canary checking every key of `by_workflow` every `interval` seconds, at peak (see the module's table)."""
    ticks = 3600 / interval
    keys = [k for ks in by_workflow.values() for k in ks]
    listing = jobs = 0.0
    for wf in by_workflow:
        runs, pages = RATES.get(wf, OTHER)
        relisted = runs * (interval + OVERLAP_S + PENDING_S) / 3600
        listing += ticks * (1 + max(1, math.ceil(relisted / 100)))
        jobs += runs * pages * (1 + RERUNS)
    parts = {"observe": OBSERVE, "per check": ticks * sum(1 + (LOG_READS if k in LOG_KEYS else 0) for k in keys),
             "listings": listing, "jobs": jobs, "ci-limits": 1}
    parts["total"] = sum(parts.values())
    return parts


def promotion_burst(by_workflow, baseline_runs=100):
    """Reads once a workflow's keys go to 100%: each reads a Blacksmith baseline of baseline_runs runs from the day before (gate.py's
    EVENTS_BASELINE_RUNS), the runs of smallest hash (stable_sample), so the keys of one workflow promoted within hours read nearly the same runs."""
    return sum(baseline_runs * RATES.get(wf, OTHER)[1] for wf in by_workflow)


def table(keymap):
    every = keys_by_workflow(keymap)
    ranked = sorted(every, key=lambda wf: -RATES.get(wf, OTHER)[0] * RATES.get(wf, OTHER)[1])
    flat = [(wf, k) for wf in ranked for k in every[wf]]
    rows = []
    for n in (3, 30, 120):
        pick = {}
        for wf, k in (flat * 2)[:n]:  # the busiest workflows first; past the map's keys, more keys of them (the worst case)
            pick.setdefault(wf, []).append(k)
        if n == 3:
            pick = {"lint-test-backend.yml": ["unit-tests", "mind-snapshot", "verify-tools"]}
        interval = cadence(n)
        r = reads(pick, interval)
        rows.append((n, len(pick), interval, r))
    return rows


def main():
    with open(os.path.join(HERE, "keys.json")) as fh:
        rows = table(json.load(fh))
    print(f"budget {BUDGET}/h, floor {FLOOR}: the canary at peak must read under {BUDGET - FLOOR}/h")
    print("keys  workflows  cadence s  observe  per check  listings  jobs  ci-limits  total")
    for n, w, interval, r in rows:
        print(f"{n:4d}  {w:9d}  {interval:9d}  {r['observe']:7.0f}  {r['per check']:9.0f}  {r['listings']:8.0f}  {r['jobs']:4.0f}  {r['ci-limits']:9.0f}  {r['total']:5.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
