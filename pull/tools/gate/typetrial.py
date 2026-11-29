#!/usr/bin/env python3
"""typetrial: reads a superci-8cpu instance-type trial (m8a.2xlarge against m8azn.3xlarge) from a type switch time T on.

  typetrial.py --switch 2026-11-28T19:05:00Z --type m8a.2xlarge
  typetrial.py --switch 2026-11-28T19:05:00Z --type m8a.2xlarge --skip-gate       # listener events only: no GitHub call, so no Blacksmith side

The speed side is the gate's: one `gate.py job unit-tests --split 50 --since T --canary` run in this process, printed as it prints itself. For a split
the gate judges speed end to end, queue + wall per shard (rows `queue + wall (per shard)` and `queue + wall tail (per shard)`, 10% margin each, gate.E2E_ROW
and gate.E2E_TAIL_ROW); its wall rows (`wall (per shard)`, `wall tail (per shard)`) and queue rows are report-only, so this tool's speed row is the two
queue + wall rows, and the wall tables are printed beside them as a reading of the type's own speed. Every per-shard number is taken from the legs that same run
judged (this tool wraps gate.evaluate_job to keep them), so the gate's rows and this tool's tables cannot disagree about which legs are in the window. Legs that
ran on a machine of another type (what is left in the pool, or hibernated, from before T) are dropped from both before the gate judges, and said. What the gate
lacks is added from the listener's own events (pull/tools/timeline):

  * boot, `machine.launched` (the CreateFleet call's start) to the machine's first `warm.ready` mark, by type, against m8azn.3xlarge's 47.6 s;
  * busy + boot $ a job, by type, against Blacksmith's billed $ a job (job.record wall_ms; each job rounded up to whole minutes at 8 vCPUs x
    $0.002/min = $0.016/min, gate.BLACKSMITH_USD_PER_VCPU_MIN). A single-use machine pays its boot and its job, whatever the pool did meanwhile;
  * failures on the trial type, with the failed legs' logs read for what an out-of-memory kill leaves (exit 137, SIGKILL, "Killed", ENOMEM).

Its cost is its own, from LIST_USD_H, not the listener's `usd` / `busy_usd` (those are the machine's whole life, idle pool dwell included, and the gate's own
`cost superci-8cpu:` line reads them). The listener prices each on-demand machine at its own type's list price since #101 (spend.go, prices.go), so the two
agree on a job's busy hour and this tool says whether they do: section 4 reads each record's busy_usd over its wall as the hourly rate the listener charged,
and checks it against the list price plus either root volume the machine can have (the set's 80 GB, or a resumed pool machine's memory + 80 GB at 1,000 MiB/s).

The verdict is one line, PASS / FAIL / INCONCLUSIVE; exit 3 on FAIL (the gate's own ROLLBACK code), else 0. Reads only: CloudWatch Logs Insights and
CloudWatch alarms of the ci-runners account (always through timeline's `--profile ci-runners`), and GitHub on the superci App's token (gate's
rules: one `gh api` each, cached under ~/.cache/superci-timeline), at most --max-calls of them, and none when fewer than --min-remaining core calls are left.
"""
import argparse
import collections
import contextlib
import io
import math
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def tools_dir(given):
    """pull/tools: --tools, $SUPERCI_TOOLS, this file's parent (it lives in tools/gate), or the checkout it is run from."""
    for d in (given, os.environ.get("SUPERCI_TOOLS"), os.path.join(HERE, ".."), os.path.join(os.getcwd(), "pull", "tools")):
        if d and os.path.exists(os.path.join(d, "gate", "gate.py")):
            return os.path.abspath(d)
    raise SystemExit("typetrial: cannot find pull/tools/gate/gate.py: pass --tools <pull/tools> or set SUPERCI_TOOLS")


def load_gate(tools):
    sys.path.insert(0, os.path.join(tools, "timeline"))
    sys.path.insert(0, os.path.join(tools, "gate"))
    import gate  # noqa: E402
    import timeline  # noqa: E402
    return gate, timeline


# ---------------------------------------------------------------------------------------------------------------------
# What the trial compares: prices, the baseline's boot, the gate's margins. Hourly prices are the on-demand list (us-east-1) plus what spend.go adds to
# every superci-8cpu machine: 80 GB of gp3, its 250 MiB/s over the free 125, and a public IPv4 address.
# ---------------------------------------------------------------------------------------------------------------------

SET = "superci-8cpu"
BASE_TYPE = "m8azn.3xlarge"
BASE_BOOT_S = 47.6  # m8azn.3xlarge, launch to warm.ready, Nov 28 (the order's measurement)
BOOT_SLACK = 1.10   # a new type's median boot may be 10% over the baseline's before it is a finding
# On-demand list prices (us-east-1): the same table as pull/prices.go (onDemandListPrice), which test_typetrial reads and compares.
LIST_USD_H = {"m8azn.3xlarge": 1.23876, "m8a.2xlarge": 0.48688}
MEM_GIB = {"m8azn.3xlarge": 48, "m8a.2xlarge": 32}  # a hibernated pool machine's root is its memory + the set's disk_gb (hib.go: hibRootGB)
DISK_GB = 80
# spend.go's constants: gp3 $0.08 a GB-month, $0.04 a MiB/s-month over 125, $0.005 an IOPS-month over 3,000, a public IPv4 $0.005 an hour.
GP3_GB_H, GP3_MBPS_H, GP3_IOPS_H, IPV4_H = 0.08 / 730, 0.04 / 730, 0.005 / 730, 0.005
EXTRA_USD_H = DISK_GB * GP3_GB_H + (250 - 125) * GP3_MBPS_H + IPV4_H   # the set's own machines: 80 GB at 250 MiB/s and 3,000 IOPS
HIB_MBPS, HIB_IOPS = 1000, 4000                                         # a hibernated pool machine's root (hib.go: hibMBps, hibVolume)
XC_OFF_SHARE = 0.25  # the cross-check holds the cost row back when more than this share of the trial type's records are at neither list-priced rate
RATE_TOL = 0.02     # the listener's implied hourly rate may differ from a list-priced one by this much before the cross-check says so
COST_PASS = 1.0     # busy+boot $/job over Blacksmith's billed $/job: at most 1.0x to keep the type; 0.8x is what the move was for
COST_GOAL = 0.8
VCPUS = 8
BOOT_MAX_S = 900    # a launch-to-ready longer than this is a clock glitch or a parked machine, not a boot
# What a kill by the kernel's OOM killer, or by anything else that is not a failed test, leaves in a leg's log (the gate's _runner_line reads the same
# "Process completed with exit code N": bun's own failed-test code is 1). Test names say "killed", so the bare word is not a mark.
OOM_PAT = re.compile(r"Process completed with exit code (?!1\b)\d+|test-files: .* (?:exited (?!1$)\d+|terminated by \S+|was stopped at .*)|"
                     r"out of memory|ENOMEM|JavaScript heap|Cannot allocate memory|received a shutdown signal|lost communication|^.*\bKilled\s+bun",
                     re.I | re.M)
OOM_137 = re.compile(r"exit code 137|exited 137|terminated by SIGKILL|\bKilled\s+bun|out of memory|ENOMEM", re.I)
PASS, FAIL, NOISE = "PASS", "FAIL", "INCONCLUSIVE"


def price_h(typ):
    if typ not in LIST_USD_H:
        raise SystemExit(f"typetrial: no list price for {typ}: add it to LIST_USD_H")
    return LIST_USD_H[typ] + EXTRA_USD_H


def pool_price_h(typ):
    """A resumed hibernated-pool machine's hour: the type's list price, its larger root (memory + disk_gb at 1,000 MiB/s and 4,000 IOPS: m8a.2xlarge is 112 GB) and
    its IPv4 address. spend.go prices a pool machine so (a pool machine's own root, not the set's 80 GB)."""
    if typ not in LIST_USD_H or typ not in MEM_GIB:
        raise SystemExit(f"typetrial: no list price or memory for {typ}: add it to LIST_USD_H and MEM_GIB")
    root = MEM_GIB[typ] + DISK_GB
    return LIST_USD_H[typ] + root * GP3_GB_H + (HIB_MBPS - 125) * GP3_MBPS_H + (HIB_IOPS - 3000) * GP3_IOPS_H + IPV4_H


def mean(xs):
    return sum(xs) / len(xs) if xs else None


def fmt(x, unit="", d=1):
    return "-" if x is None else f"{x:.{d}f}{unit}"


def gmean(ratios):
    return math.exp(sum(math.log(r) for r in ratios) / len(ratios)) if ratios else None


# ---------------------------------------------------------------------------------------------------------------------
# Pure parts: boot, cost, per-shard tables. They take plain lists, so test_typetrial can feed them a window written by hand.
# ---------------------------------------------------------------------------------------------------------------------

def boots_of(events, ts, on_clock):
    """{inst: (type, kind, boot_s)} from machine.launched and warm.ready events: the launch is the CreateFleet call's start (`requested`, the listener's
    clock), the end the machine's first warm.ready on the listener's clock. kind is "pool" for a hibernated pool's launch (step hib-<type>: its root is
    larger and encrypted) and "live" for any other. A machine with no launch or no warm.ready has no boot, and a boot over BOOT_MAX_S is not one."""
    launched, ready = {}, {}
    for e in events:
        inst = e.get("inst")
        if not inst:
            continue
        if e["ev"] == "machine.launched" and inst not in launched:
            start = ts(e["requested"]) if e.get("requested") else e["t"]
            launched[inst] = (e.get("type"), "pool" if str(e.get("step") or "").startswith("hib-") else "live", start)
        elif e["ev"] == "warm.ready":
            t = on_clock(e)
            ready[inst] = min(ready.get(inst, t), t)
    out = {}
    for inst, (typ, kind, start) in launched.items():
        if inst in ready and 0 < ready[inst] - start < BOOT_MAX_S:
            out[inst] = (typ, kind, ready[inst] - start)
    return out


def implied_rate(r):
    """The hourly rate the listener charged for a job record: its busy_usd (the machine's hourly price x the job's wall, spend.go) over the wall, or None."""
    if r.get("busy_usd") is None or not r.get("wall_ms"):
        return None
    return float(r["busy_usd"]) / (r["wall_ms"] / 3.6e6)


def rate_class(r, typ):
    """What the listener's hourly rate for a record is: "plain" (the type's list price + the set's own 80 GB root), "pool" (list price + a resumed pool machine's larger
    root: spend.go prices a hibernated-pool machine's root at its own size), "off" (neither, within RATE_TOL: a flat per-vCPU rate, a type with no list price, a stale
    table), or None for a record with no busy_usd."""
    x = implied_rate(r)
    if x is None:
        return None
    for name, want in (("plain", price_h(typ)), ("pool", pool_price_h(typ))):
        if abs(x - want) <= RATE_TOL * want:
            return name
    return "off"


def cross_check(records, typ):
    """The listener's own pricing of the trial type's job records against LIST_USD_H: {"n", "plain", "pool", "off", "median"} over records of `typ` with a wall and a busy_usd.
    The listener prices each on-demand machine at its type's list price (prices.go, #101): they should agree, within RATE_TOL, on one of the two root volumes a machine has."""
    cls = [(rate_class(r, typ), implied_rate(r)) for r in records if r.get("type") == typ]
    cls = [(c, x) for c, x in cls if c is not None]
    rates = sorted(x for c, x in cls)
    return {"n": len(cls), "plain": sum(1 for c, x in cls if c == "plain"), "pool": sum(1 for c, x in cls if c == "pool"),
            "off": sum(1 for c, x in cls if c == "off"), "median": rates[len(rates) // 2] if rates else None}


def job_costs(records, boots, typ):
    """[(usd, wall_s, boot_s, boot_known)] for the successful-or-failed legs of the trial's job records on `typ`: the hourly price x (boot + wall) / 3600, priced from the
    list (price_h), or, for a record the listener charged at a resumed pool machine's larger root (rate_class "pool"), pool_price_h: the root is what the machine had.
    A job whose machine posted no warm.ready takes the median boot of `typ`, and says so (boot_known False). A record with no wall (cancelled in the
    queue) is no job."""
    own = sorted(b for t, k, b in boots.values() if t == typ)
    med = own[len(own) // 2] if own else None
    rows = []
    for r in records:
        if r.get("type") != typ or not r.get("wall_ms"):
            continue
        b = boots.get(r.get("inst"))
        known = b is not None and b[0] == typ
        boot = b[2] if known else med
        if boot is None:
            continue
        wall = r["wall_ms"] / 1000
        per_h = pool_price_h(typ) if rate_class(r, typ) == "pool" else price_h(typ)
        rows.append((per_h * (boot + wall) / 3600, wall, boot, known))
    return rows


def blacksmith_usd(wall_s, rate):
    """One Blacksmith job's bill: its started-to-completed time rounded up to whole minutes x vCPUs x the per-vCPU-minute price (gate.cost_lines' rule)."""
    return math.ceil(wall_s / 60) * VCPUS * rate


def size_of_leg(G, o):
    """A leg's machine size as the gate reads it (a name that carries none falls back to its runner label's)."""
    return G.leg_size(o) if hasattr(G, "leg_size") else G.shard_size(o.name)


def shard_table(S, B, ceiling, G, T, only_size="8cpu", sample=None):
    """Per shard of one machine size, from the legs the gate judged: [(key, s_n, s_median, s_p90, b_n, b_median, b_p90)] by shard key, and the geometric means
    of the median and p90 ratios over the shards with a sample on both halves (p90 only where both have the gate's MIN_TAIL_LEGS). `sample` is what a leg
    contributes: the gate's wall_sample (default), or e2e_sample for queue + wall, which is what a split's speed is judged on."""
    sample = sample or G.wall_sample
    keep = lambda obs: [o for o in obs if o.name and size_of_leg(G, o) == only_size]
    sw, bw = G.shard_walls(keep(S), ceiling, sample), G.shard_walls(keep(B), ceiling, sample)
    rows, med, tail = [], [], []
    for k in sorted(set(sw) | set(bw), key=lambda k: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", k)]):
        a, b = sw.get(k) or [], bw.get(k) or []
        row = (k, len(a), T.q(a, 50), T.q(a, 90), len(b), T.q(b, 50), T.q(b, 90))
        rows.append(row)
        if a and b and row[2] and row[5]:
            med.append(row[2] / row[5])
            if len(a) >= G.MIN_TAIL_LEGS and len(b) >= G.MIN_TAIL_LEGS and row[3] and row[6]:
                tail.append(row[3] / row[6])
    return rows, gmean(med), len(med), gmean(tail), len(tail)


def half_runs(obs, G, size="8cpu", ceiling=None, sample=None):
    """Runs of one half that carry legs of the size with a sample: what the gate's MIN_SHARD_RUNS counts (for queue + wall, a leg with a queue wait and a wall)."""
    sample = sample or G.wall_sample
    return len({o.run_id for o in obs if o.name and size_of_leg(G, o) == size and sample([o], ceiling)})


def leg_key(run, name):
    return (run, name)


def verdict(speed, boot, cost, fail):
    """(PASS | FAIL | INCONCLUSIVE, [one line a section]) from the four sections' (status, text). FAIL is any FAIL; INCONCLUSIVE is a section not yet judged."""
    parts = {"speed": speed, "boot": boot, "cost": cost, "failures": fail}
    lines = [f"{s:12} {k}: {t}" for k, (s, t) in parts.items()]
    states = {s for s, t in parts.values()}
    return (FAIL if FAIL in states else NOISE if NOISE in states else PASS), lines


# ---------------------------------------------------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------------------------------------------------

def read_events(T, profile, lo, hi):
    where = f'msg = "tl" and set = "{SET}" and (ev = "machine.launched" or ev = "warm.ready")'
    return T.listener_events(profile, lo, hi, where=where)


def read_records(G, profile, lo, hi, workflow, job):
    return [e for e in G.job_records(profile, lo, hi) if e.get("set") == SET and G.record_workflow(e) == workflow and G.matches(e.get("name") or "", job)]


class Budget:
    """GitHub calls: every `gh api` of this process goes through T.AUTH.gh, which this wraps to count and to stop at the cap."""

    def __init__(self, T, cap):
        self.n, self.cap, self.T = 0, cap, T
        real = T.AUTH.gh

        def counted(args, *a, **k):
            if self.n >= cap:
                raise SystemExit(f"typetrial: GitHub call budget of {cap} reached; nothing more is read (the cache keeps what was)")
            self.n += 1
            return real(args, *a, **k)

        T.AUTH.gh = counted

    def remaining_core(self):
        import json
        p = self.T.AUTH.gh(["api", "rate_limit"])
        self.n += 1
        try:
            return int(json.loads(p.stdout)["resources"]["core"]["remaining"])
        except (ValueError, KeyError, TypeError):
            return None


def oom_scan(G, T, repo, cache, failed, max_reads):
    """Read the logs of the failed trial-type legs (records) for a kill's marks. [(run, name, [marks])], logs read, legs unread."""
    gh = T.GitHub(repo, T.Cache(cache))
    out, read, unread = [], 0, 0
    for r in failed:
        if read >= max_reads:
            unread += 1
            continue
        try:
            jobs = gh.run_jobs(r["run"], attempts="all")
            job = G.rest_job_of(r, jobs)
            if job is None:
                unread += 1
                continue
            log = gh.log(job["id"])
        except SystemExit:
            unread += 1
            continue
        read += 1
        marks = sorted({m.group(0).strip()[:100] for m in OOM_PAT.finditer(log)})
        if marks:
            out.append((r["run"], r.get("name"), marks))
    return out, read, unread


# ---------------------------------------------------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------------------------------------------------

def typed_legs(records):
    """{(run, name): {types}} of every job record: what machine type ran each leg (a rerun attempt may run on another)."""
    out = collections.defaultdict(set)
    for r in records:
        if r.get("type"):
            out[leg_key(r.get("run"), r.get("name"))].add(r["type"])
    return out


def run(a):
    tools = tools_dir(a.tools)
    G, T = load_gate(tools)
    typ = a.type
    price_h(typ)
    now = time.time()
    since = T.ts(a.switch)
    budget = Budget(T, a.max_calls)
    spy = {}

    # ---- the listener's side: records and machine events of the window (and of the baseline before T)
    recs_all = read_records(G, a.profile, since, now + 600, a.workflow, a.job)
    recs = [r for r in recs_all if (T.ts(r.get("queue_time") or r.get("finish_time")) or 0) >= since]
    types = typed_legs(recs)
    ev_lo = since - 1800
    events = read_events(T, a.profile, ev_lo, now + 600)
    boots = boots_of(events, T.ts, T.on_listener_clock)
    census = collections.Counter(r.get("type") or "no machine" for r in recs)
    print(f"typetrial: {a.job} on {SET} since {T.iso(since)} ({(now - since) / 3600:.2f} h), trial type {typ}; legs by machine type: "
          + ", ".join(f"{t} {n}" for t, n in census.most_common()))
    other = {k for k, ts_ in types.items() if typ not in ts_}
    print(f"  {len(other)} legs ran only on other types (machines from before T: pool or hibernated) and are left out of the judged legs")

    # ---- the gate, on the trial-type legs
    speed, rows, S_kept, B_obs, ceiling = (NOISE, "gate not run (--skip-gate)"), [], [], [], None
    byname = {}
    if not a.skip_gate:
        left = budget.remaining_core()
        if left is not None and left < a.min_remaining:
            raise SystemExit(f"typetrial: {left} GitHub core calls remain, under --min-remaining {a.min_remaining}: not reading (use --skip-gate for the listener's side alone)")
        print(f"  GitHub core calls remaining: {left}")
        real_eval = G.evaluate_job

        def evaluate(S, B, ceil, unexplained, *args, **kw):
            kept = [o for o in S if leg_key(o.run_id, o.name) not in other]
            spy.update(S=kept, B=B, ceiling=ceil, dropped=len(S) - len(kept))
            out = real_eval(kept, B, ceil, unexplained, *args, **kw)
            spy["rows"] = out
            return out

        G.evaluate_job = evaluate
        argv = ["--profile", a.profile, "job", a.job, "--workflow", a.workflow, "--branch-glob", a.branch_glob, "--since", a.switch, "--split", str(a.split), "--canary"]
        buf, code = io.StringIO(), None
        with contextlib.redirect_stdout(buf):
            code = G.main(argv)
        print(f"\n== 1. the gate: gate.py job {a.job} --split {a.split} --since {a.switch} --canary (exit {code}); its legs on other types dropped first "
              f"({spy.get('dropped', '?')} superci legs)\n")
        print("\n".join("   " + line for line in buf.getvalue().splitlines()))
        rows = spy.get("rows") or []
        S_kept, B_obs, ceiling = spy.get("S") or [], spy.get("B") or [], spy.get("ceiling")
        byname = {r.name: r for r in rows}

    # ---- per shard, from those legs
    gm_med = gm_tail = gm_wall = gm_wall_tail = None
    if S_kept:
        for what, sample, med_margin, tail_margin in (("queue + wall", G.e2e_sample, 1 + G.E2E_MARGIN, 1 + G.E2E_MARGIN), ("wall, report-only", G.wall_sample, 1 + G.WALL_MARGIN, 1 + G.TAIL_MARGIN)):
            trs, gm, n_med, gt, n_tail = shard_table(S_kept, B_obs, ceiling, G, T, sample=sample)
            heading = 2 if sample is G.e2e_sample else "2b"
            print(f"\n== {heading}. per shard, 8 vCPU legs on {typ} against Blacksmith's 8 vCPU legs of the same window ({what}, seconds; median / p90; legs a half)\n")
            print(f"   {'shard':24} {'superci med':>11} {'p90':>7} {'legs':>5} {'blacksmith med':>15} {'p90':>7} {'legs':>5} {'med ratio':>10} {'p90 ratio':>10}")
            for k, sn, sm, sp, bn, bm, bp in trs:
                r1 = f"{sm / bm:.3f}x" if sn and bn and sm and bm else "-"
                r2 = f"{sp / bp:.3f}x" if sn >= G.MIN_TAIL_LEGS and bn >= G.MIN_TAIL_LEGS and sp and bp else "-"
                print(f"   {k:24} {fmt(sm):>11} {fmt(sp):>7} {sn:>5} {fmt(bm):>15} {fmt(bp):>7} {bn:>5} {r1:>10} {r2:>10}")
            sr, br = half_runs(S_kept, G, ceiling=ceiling, sample=sample), half_runs(B_obs, G, ceiling=ceiling, sample=sample)
            print(f"\n   geometric mean of the per-shard median {what} ratios (superci / Blacksmith): {fmt(gm, 'x', 3)} over {n_med} shards; gate FAILs beyond chance above {med_margin:.2f}x"
                  + ("" if sample is G.e2e_sample else " (no rollback: wall is report-only in a split)"))
            print(f"   geometric mean of the per-shard p90 ratios: {fmt(gt, 'x', 3)} over {n_tail} shards with {G.MIN_TAIL_LEGS}+ legs a half; gate FAILs beyond chance above {tail_margin:.2f}x"
                  + ("" if sample is G.e2e_sample else " (no rollback)"))
            if sample is G.e2e_sample:
                gm_med, gm_tail, e2e_runs = gm, gt, (sr, br, n_med)
            else:
                gm_wall, gm_wall_tail = gm, gt
        sr, br, n_med = e2e_runs
        print(f"   runs with 8 vCPU legs with a queue + wall: {sr} superci, {br} Blacksmith (the gate judges a size at {G.MIN_SHARD_RUNS} a half and {G.MIN_PAIRED_SHARDS} paired shards; shards paired now: {n_med})")
        hours = max((now - since) / 3600, 1e-9)
        if sr < G.MIN_SHARD_RUNS or br < G.MIN_SHARD_RUNS:
            rate = min(sr, br) / hours
            more = G.MIN_SHARD_RUNS - min(sr, br)
            print(f"   at this window's rate ({sr / hours:.1f} superci, {br / hours:.1f} Blacksmith runs with 8 vCPU legs an hour) the smaller half needs "
                  + (f"{more} more runs, about {more / rate:.1f} h" if rate > 0 else "runs it has not had yet"))
        speed_rows = [r for r in (byname.get(G.E2E_ROW), byname.get(G.E2E_TAIL_ROW)) if r is not None]
        gate_failed = any(r.status == FAIL for r in speed_rows)
        gate_judged = len(speed_rows) == 2 and all(r.status == "PASS" for r in speed_rows)
        enough = sr >= G.MIN_SHARD_RUNS and br >= G.MIN_SHARD_RUNS
        over = 1 + G.E2E_MARGIN
        wall_note = f"; wall (report-only) gm {fmt(gm_wall, 'x', 3)}, tail gm {fmt(gm_wall_tail, 'x', 3)}"
        if gate_failed or (enough and ((gm_med is not None and gm_med > over) or (gm_tail is not None and gm_tail > over))):
            speed = (FAIL, f"queue + wall gm {fmt(gm_med, 'x', 3)}, tail gm {fmt(gm_tail, 'x', 3)} (margin {over:.2f}x), gate: " + ", ".join(f"{r.name} {r.status}" for r in speed_rows) + wall_note)
        elif gate_judged and gm_med is not None and gm_med <= over and (gm_tail is None or gm_tail <= over):
            speed = (PASS, f"queue + wall gm {fmt(gm_med, 'x', 3)}, tail gm {fmt(gm_tail, 'x', 3)}, judged on {sr}+{br} runs" + wall_note)
        else:
            speed = (NOISE, f"not judged yet: {sr} superci and {br} Blacksmith runs with 8 vCPU legs (want {G.MIN_SHARD_RUNS}), {n_med} shards paired (want {G.MIN_PAIRED_SHARDS})")
    else:
        speed = (NOISE, "no 8 vCPU leg on the trial type in the judged window" if not a.skip_gate else speed[1])

    # ---- boot, by type
    mine = sorted(b for t, k, b in boots.values() if t == typ)
    print(f"\n== 3. boot (machine.launched's CreateFleet call to the first warm.ready), seconds, machines launched from {T.iso(ev_lo)}\n")
    by = collections.defaultdict(list)
    for t, k, b in boots.values():
        by[(t, k)].append(b)
    for (t, k), xs in sorted(by.items()):
        print(f"   {t:16} {k:5} n={len(xs):4}  median {fmt(T.q(xs, 50))}  p90 {fmt(T.q(xs, 90))}  mean {fmt(mean(xs))}")
    live = sorted(b for t, k, b in boots.values() if t == typ and k == "live")
    use = live or mine
    med_boot = T.q(use, 50) if use else None
    if med_boot is None:
        boot = (NOISE, f"no {typ} machine has posted warm.ready yet")
    elif len(use) < a.min_boots:
        boot = (NOISE, f"{len(use)} {typ} boots (want {a.min_boots}): median {med_boot:.1f} s against {BASE_BOOT_S} s")
    elif med_boot > BASE_BOOT_S * BOOT_SLACK:
        boot = (FAIL, f"median boot {med_boot:.1f} s on {typ} against m8azn's {BASE_BOOT_S} s (over {BOOT_SLACK:.2f}x)")
    else:
        boot = (PASS, f"median boot {med_boot:.1f} s on {typ} against m8azn's {BASE_BOOT_S} s")
    print(f"   baseline m8azn.3xlarge (the order's number): {BASE_BOOT_S} s; this type's live-launch median: {fmt(med_boot, ' s')} ({len(use)} boots)")

    # ---- $ a job
    own = job_costs(recs, boots, typ)
    rate = G.BLACKSMITH_USD_PER_VCPU_MIN
    b_costs = [blacksmith_usd(o.wall, rate) for o in B_obs if o.name and size_of_leg(G, o) == "8cpu" and o.wall is not None]
    s_mean, b_mean = mean([c[0] for c in own]), mean(b_costs)
    print(f"\n== 4. busy + boot USD a job: {typ} at ${price_h(typ):.4f}/h (list ${LIST_USD_H[typ]} + gp3, IPv4 ${EXTRA_USD_H:.4f}; ${pool_price_h(typ):.4f}/h for a resumed pool machine's larger root) x (boot + wall); "
          f"Blacksmith ${VCPUS} vCPU x ${rate}/min, each job rounded up to whole minutes\n")
    print(f"   superci {typ}: ${fmt(s_mean, '', 4)} a job over {len(own)} legs (wall mean {fmt(mean([c[1] for c in own]))} s, boot mean {fmt(mean([c[2] for c in own]))} s; "
          f"{sum(1 for c in own if not c[3])} legs priced at the type's median boot for want of a warm.ready)")
    print(f"   Blacksmith 8 vCPU: ${fmt(b_mean, '', 4)} a job over {len(b_costs)} legs (billed minutes mean {fmt(mean([math.ceil(o.wall / 60) for o in B_obs if o.name and size_of_leg(G, o) == '8cpu' and o.wall is not None]), '', 2)})")
    if a.baseline_hours:
        lo = since - a.baseline_hours * 3600
        base_recs = [r for r in read_records(G, a.profile, lo, since, a.workflow, a.job) if (T.ts(r.get("queue_time") or r.get("finish_time")) or 0) < since]
        base_boots = boots_of(read_events(T, a.profile, lo - 1800, since), T.ts, T.on_listener_clock)
        base = job_costs(base_recs, base_boots, BASE_TYPE)
        bb = sorted(b for t, k, b in base_boots.values() if t == BASE_TYPE and k == "live")
        print(f"   baseline {BASE_TYPE} over the {a.baseline_hours:g} h before T: ${fmt(mean([c[0] for c in base]), '', 4)} a job over {len(base)} legs "
              f"(wall mean {fmt(mean([c[1] for c in base]))} s), median live boot {fmt(T.q(bb, 50) if bb else None, ' s')} over {len(bb)} boots")
    xc = cross_check(recs, typ)
    if xc["n"]:
        print(f"   cross-check with the listener's own prices (job.record busy_usd over its wall, spend.go, #101): {xc['n']} {typ} records, median ${xc['median']:.4f}/h; "
              f"{xc['plain']} at the list price + the set's root (${price_h(typ):.4f}), {xc['pool']} at the list price + a pool machine's root (${pool_price_h(typ):.4f}), "
              f"{xc['off']} at neither (more than {RATE_TOL:.0%} off both)")
    else:
        print("   cross-check with the listener's own prices: no record of the type carries busy_usd")
    xc_off = xc["n"] >= 10 and xc["off"] > XC_OFF_SHARE * xc["n"]
    ratio = s_mean / b_mean if s_mean is not None and b_mean else None
    print(f"   ratio superci / Blacksmith: {fmt(ratio, 'x', 2)} (keep the type at {COST_PASS:.1f}x or under; the move was for {COST_GOAL:.1f}x)")
    if not own:
        cost = (NOISE, f"no {typ} job record with a wall yet")
    elif ratio is None:
        cost = (NOISE, f"${fmt(s_mean, '', 4)} a job; no Blacksmith side read" + (" (--skip-gate)" if a.skip_gate else ""))
    elif len(own) < a.min_legs:
        cost = (NOISE, f"{len(own)} {typ} legs (want {a.min_legs}): {ratio:.2f}x so far")
    elif ratio > COST_PASS:
        cost = (FAIL, f"{ratio:.2f}x Blacksmith's billed $/job (over {COST_PASS:.1f}x)")
    else:
        cost = (PASS, f"{ratio:.2f}x Blacksmith's billed $/job" + ("" if ratio <= COST_GOAL else f" (over the {COST_GOAL:.1f}x goal)"))
    if xc_off and cost[0] in (PASS, FAIL):
        cost = (NOISE, f"{cost[1]}, but the listener charged {xc['off']} of {xc['n']} {typ} records at neither list-priced rate (median ${xc['median']:.4f}/h): the price table here or the listener's is stale; read before judging")

    # ---- failures
    trial_recs = [r for r in recs if r.get("type") == typ]
    concl = collections.Counter(r.get("conclusion") for r in trial_recs)
    print(f"\n== 5. failures on {typ}: " + ", ".join(f"{k} {v}" for k, v in concl.most_common()) + f" of {len(trial_recs)} legs")
    failed = [r for r in trial_recs if r.get("conclusion") == "failure"]
    marks, read, unread = [], 0, len(failed)
    if failed and not a.skip_gate:
        marks, read, unread = oom_scan(G, T, a.repo, a.cache, failed, a.max_log_reads)
    for run_id, name, ms in marks:
        print(f"   run {run_id} {name}: {'; '.join(ms)}")
    print(f"   {read} failed-leg logs read, {unread} not read" + ("" if a.skip_gate else "; marks looked for: exit codes other than bun's 1, a test file exited or terminated by a signal, out of memory, ENOMEM, a runner shutdown signal"))
    oom = [m for m in marks if any(OOM_137.search(x) for x in m[2])]
    rows_fail = byname.get("failures (superci)") if not a.skip_gate and rows else None
    if oom:
        fail = (FAIL, f"{len(oom)} failed legs show an out-of-memory-looking exit (137, SIGKILL, out of memory): " + ", ".join(f"run {m[0]}" for m in oom[:5]))
    elif rows_fail is not None and rows_fail.status == FAIL:
        fail = (FAIL, f"the gate's failures row: {rows_fail.value}")
    elif marks:
        fail = (NOISE, f"{len(marks)} failed legs ended by a signal or an exit that is not bun's 1, none an OOM mark: read them")
    elif failed and unread:
        fail = (NOISE, f"{unread} failed legs unread")
    elif not trial_recs:
        fail = (NOISE, f"no {typ} leg has finished yet")
    else:
        fail = (PASS, f"{len(failed)} failed legs of {len(trial_recs)}, none OOM-looking")

    # ---- verdict
    word, why = verdict(speed, boot, cost, fail)
    print(f"\n== verdict for {typ} since {T.iso(since)}: {word}")
    for line in why:
        print(f"   {line}")
    print(f"   (GitHub calls this run: {budget.n} of {a.max_calls})")
    return 3 if word == FAIL else 0


def build_parser():
    p = argparse.ArgumentParser(prog="typetrial", description=__doc__.split("\n")[0])
    p.add_argument("--switch", required=True, help="T, when the type switch took effect (the listener restarted on the trial config), 2026-11-28T19:05:00Z")
    p.add_argument("--type", required=True, choices=sorted(LIST_USD_H), help="the trial type (m8a.2xlarge; m8azn.3xlarge reads the baseline's own window)")
    p.add_argument("--job", default="unit-tests")
    p.add_argument("--workflow", default="lint-test-backend.yml")
    p.add_argument("--split", type=int, default=50)
    p.add_argument("--branch-glob", default="*")
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "ci-runners"))
    p.add_argument("--repo", default="Authentic-Intelligence/megpt-mono")
    p.add_argument("--cache", default=os.path.expanduser("~/.cache/superci-timeline"))
    p.add_argument("--tools", help="pull/tools (default: the parent of this file, $SUPERCI_TOOLS, or ./pull/tools)")
    p.add_argument("--skip-gate", action="store_true", help="the listener's side only (boot, $ a job on superci, failures' counts): no GitHub call, no Blacksmith side, no verdict on speed")
    p.add_argument("--baseline-hours", type=float, default=3.0, help="also price m8azn.3xlarge's legs of this many hours before T the same way (0: not)")
    p.add_argument("--max-calls", type=int, default=120, help="GitHub calls this run may make (cached answers cost none)")
    p.add_argument("--min-remaining", type=int, default=1500, help="read no GitHub when fewer core calls than this remain")
    p.add_argument("--max-log-reads", type=int, default=40, help="failed-leg logs to read for OOM marks")
    p.add_argument("--min-boots", type=int, default=20, help="boots of the trial type before the boot row judges")
    p.add_argument("--min-legs", type=int, default=100, help="legs of the trial type before the cost row judges")
    return p


def main(argv=None):
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
