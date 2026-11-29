#!/usr/bin/env python3
"""costline: superci's cost ship gate, read-only. Total AWS $ per job against what Blacksmith would bill for the same jobs, per set and overall.

  python3 -I costline.py [--timeline DIR] [--days 7] [--today] [--json] [--recon] [--window LO HI] [--priced-from ISO] [--hand-check N]

It reads through ../timeline/timeline.py (--timeline DIR for another copy): its require_ci_runners() checks the account first, its aws() passes --profile ci-runners,
and its insights() runs Logs Insights. It reads CloudWatch Logs Insights (the listener's `job.record` events and lifecycle marks) and CloudWatch
metrics (namespace superci-pull). It writes nothing. ready.py calls compute() in-process for its cost gate (the 7-day list-priced $/job against
Blacksmith's billed $/job, with the split of the last 24 h).

What a line says
  AWS $      all spend of the set: every machine-second the listener paid for, boot, idle pool, busy and hibernated (EBS only).
  jobs       the set's job.records that ran (wall_ms > 0), the jobs gate.py's window_cost_line counts.
  Blacksmith the same jobs billed by gate.py's rule: ceil(wall_ms / 60 s) x vCPUs x 0.002 USD (2vcpu 0.004, 4vcpu 0.008, 8vcpu 0.016 a minute).
  idle %     the part of the set's spend outside a running job and outside hibernation (boot, waiting pool, machines that never took a job).
  hibernated the part spent on asleep machines' volumes (spend.go hibVolumePerHour).

How the per-set spend is attributed (why not JobCostUSD): job.record's usd, and so JobCostUSD + JobIdleCostUSD, covers only a machine that ran
a job, from its launch to the job's finish. A machine reaped without a job, a pool machine still waiting, a hibernated machine's volume are not in
any record. So the spend is rebuilt from the machine count the listener itself prices, per set and per five minutes:
  awake machine-hours x awake $/h  +  asleep machine-hours x hibernated volume $/h
  machine-hours  Machines and HibernatedMachines (Sum over the datapoints, over Machines' SampleCount). Machines counts every machine, asleep ones too.
  awake $/h      the set's busy rate: busy_usd / job wall hours of the job.records, three hours around each hour (spend.go's price(): the
                 spot price or 0.155 x cpu on demand, plus gp3 and IPv4). Hours with no job borrow the nearest rate; a set with no record falls back to
                 spend.go's on-demand formula.
  asleep $/h     hibVolumePerHour(rootGB): rootGB x 0.08/730 + 875 MiB/s x 0.04/730 + 1,000 IOPS x 0.005/730.

Two prices (the cost gate uses the list-priced one)
  listener-priced  the number above: what spend.go charges and SpendTodayUSD holds. spend.go prices every on-demand machine at 0.155 x the set's vCPUs
                   (m8azn.3xlarge's rate per vCPU) whatever its type, so a cheaper type is overcharged; a spot machine is its AZ/type's EC2 spot price now
                   (DescribeSpotPriceHistory), or the on-demand estimate until it is priced. This column reconciles to SpendTodayUSD within 2%.
  list-priced      the same awake machine-hours split by the type mix of the machines alive in each five minutes (machine.launched's set, type, lifecycle, to the earlier of
                   machine.ended and poweroff; one with neither is alive 8 h at most), each on-demand machine at the type's list price (LIST_OD) plus the same
                   volumes and IPv4, each spot machine at its real price (the busy rate of that set's spot records of the type, as above). Hibernated volumes are unchanged.
                   An on-demand type not in LIST_OD keeps the listener's price and is named in `pricing_notes`.
  The timeline mix is checked against the gauge twice: alive machine-hours against Machines' (alive_machine_h, gauge_machine_h), and the mix priced the listener's way
  against the listener-priced column (listener_mix_usd). --priced-from ISO is the release time of the listener's per-type pricing: from then on the two columns should
  agree, and a set (or the total) over $1 that differs by more than 2% is flagged and the exit status is 3.

Split of the spend (new; the lines above are unchanged)
  Each set's list-priced AWS $ is split into five parts that sum to it, printed as `<set> split <window>: idle $X (p%), reserve EBS ..., refill ..., cold boot ..., busy ...`
  (and `TOTAL split <window>`; in --json `split`, with `detail_usd`: each part by cause). The 7-day window prints `split 7d: not computed` (its events are a few hundred queries).
    reserve EBS   asleep machine-hours x the hibernated volume $/h: the existing `hibernated` part, from the gauges. MEASURED (gauge).
    busy          job wall (start_time to finish_time of the job.records), at the machine's list rate. MEASURED (events).
    cold boot     a machine launched after its job was queued (job.record warm = false), launch to the job's start; a reserve machine EC2 resumed after the job was queued,
                  from the job's queue_time to its start. MEASURED (events).
    refill        reserve machines (machine.launched step hib-*): launch to warm.ready (boot, hydrate, pin); the one-use machine's turnover (job.got to the job's start when
                  it did not sleep, the job's finish to its end); and the time from warm.ready until the gauge lists the machine asleep (below). MEASURED except the last.
    idle          booted, warm machines with no job: a running-pool machine (any other step) from launch to its job or its end (its boot is the pool's); a reserve machine from
                  EC2's `running` at its resume until its job was queued. MEASURED (events).
  How machine-seconds are attributed (split_segments, pure): a machine is billed from machine.launched to the listener's terminate (machine.ended; EC2's shutting-down is
  within a second of it), except while a reserve machine sleeps. Each is cut at warm.ready, EC2's second `running` (R2, the resume; /superci-pull/ec2-state of both regions),
  the job's queue_time, job.got, start and finish. Seconds asleep are in no part but `reserve EBS`.
  ESTIMATED: (a) the hibernating phase. The marks end at warm.ready, and EC2 refuses a hibernation until about two minutes after launch (hib.go hibReady; retried 15 s, then
  doubling) and lists the machine stopped 7 to 36 s after it takes it (parkLate), so a reserve machine is awake and in no mark for about 3 minutes from launch. The gauge's
  awake machine-hours less the machine-seconds the marks account for is that residual; it is added to `refill` (sets with a reserve) at the set's mean list rate and printed in
  --json as `unmarked_usd` and `unmarked_h`. A negative residual scales the measured parts down instead (`scale`). (b) The price of a machine-second is the list rate of its
  type (attribute_list's), the hour's spot rate for a spot machine. (c) A mark's clock is the machine's, moved by offset_ms; seconds-level error per machine.
"""
import argparse
import collections
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import time

PROFILE = "ci-runners"
REGION = "us-east-1"
NS = "superci-pull"
MAX_AGE_S = 8 * 3600  # config.json max_age_hours: a machine with no end event is not taken as alive longer
BIN = 300  # seconds: the grid of every series here
BLACKSMITH_USD_PER_VCPU_MIN = 0.002  # gate.py BLACKSMITH_USD_PER_VCPU_MIN: 2vcpu 0.004, 4vcpu 0.008, 8vcpu 0.016, 16vcpu 0.032, 32vcpu 0.064 a minute
# spend.go
OD_PER_VCPU_HOUR = 0.155
GP3_PER_GB_HOUR = 0.08 / 730
GP3_PER_MBPS_HOUR = 0.04 / 730
GP3_PER_IOPS_HOUR = 0.005 / 730
IPV4_PER_HOUR = 0.005
HIB_IOPS, HIB_MBPS = 4000, 1000  # hib.go
# config.json at fork main 3730a3c: disk_gb per size; the hibernated root is the type's memory GiB + disk_gb (hib.go hibRootGB), m8azn.xlarge 16, m8azn.3xlarge 48.
DISK_GB = {"superci-2cpu": 40, "superci-4cpu": 60, "superci-8cpu": 80, "superci-16cpu": 120, "superci-32cpu": 150}
DISK_MBPS_IOPS = {"superci-4cpu": (1000, 4000)}  # default 250 MiB/s and 3,000 IOPS
HIB_ROOT_GB = {"superci-4cpu": 16 + 60, "superci-8cpu": 48 + 80}


# On-demand list prices, us-east-1 and us-east-2, Linux, shared tenancy ($/h). spend.go prices every on-demand machine at 0.155 x the set's vCPUs whatever its type.
LIST_OD = {"m8azn.xlarge": 0.41292, "m8azn.3xlarge": 1.23876, "m8a.xlarge": 0.24344, "m8a.2xlarge": 0.48688, "c8a.xlarge": 0.21554, "c8a.2xlarge": 0.43108,
           "r8a.xlarge": 0.31952}


def vcpus(set_name):
    m = re.match(r"superci-(\d+)cpu", set_name)  # gate.py's window_cost_line reads the size the same way
    return int(m.group(1)) if m else 0


def od_rate(set_name):
    """spend.go price() of an on-demand machine of the set, from config.json's volume: the rate a set with no job.record falls back to."""
    cpu = vcpus(set_name)
    mbps, iops = DISK_MBPS_IOPS.get(set_name, (250, 3000))
    return (OD_PER_VCPU_HOUR * max(1, cpu) + DISK_GB.get(set_name, 100) * GP3_PER_GB_HOUR + (mbps - 125) * GP3_PER_MBPS_HOUR
            + max(0, iops - 3000) * GP3_PER_IOPS_HOUR + IPV4_PER_HOUR)


def volume_extras(set_name):
    """What a machine of the set costs an hour besides its instance: gp3 storage and throughput, IPv4 (spend.go), the same whatever the type."""
    return od_rate(set_name) - OD_PER_VCPU_HOUR * max(1, vcpus(set_name))


def hib_rate(set_name):
    return HIB_ROOT_GB.get(set_name, 128) * GP3_PER_GB_HOUR + (HIB_MBPS - 125) * GP3_PER_MBPS_HOUR + (HIB_IOPS - 3000) * GP3_PER_IOPS_HOUR


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def grid(t):
    return int(t // BIN * BIN)


# ---------------------------------------------------------------------------------------------------------------------
# reads
# ---------------------------------------------------------------------------------------------------------------------

TIMELINE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "timeline")


def load_timeline(path=None):
    sys.path.insert(0, os.path.abspath(path or TIMELINE_DIR))
    import timeline  # noqa: E402  (pull/tools/timeline, or --timeline DIR)
    return timeline


def ensure_credentials(T):
    """The profile reads its credentials from the environment; take them from the CLI's export if the shell has none. Nothing is printed.
    The account is checked first (timeline.require_ci_runners): an operator's host may export another account's keys, which beat AWS_PROFILE."""
    T.require_ci_runners(["aws", "--profile", PROFILE])
    if os.environ.get("AWS_ACCESS_KEY_ID"):
        return
    p = subprocess.run(["aws", "--profile", PROFILE, "configure", "export-credentials", "--format", "env"], capture_output=True, text=True)
    for line in p.stdout.splitlines():
        m = re.match(r"export (AWS_\w+)=(.*)", line)
        if m:
            os.environ[m.group(1)] = m.group(2)


def f(row, key):
    try:
        return float(row.get(key) or 0)
    except ValueError:
        return 0.0


class Reader:
    def __init__(self, T):
        self.T = T
        T.require_ci_runners(["aws", "--profile", PROFILE])  # before the threads start, for any caller of compute() (ready.py's cost gate)
        self.insights_calls = 0

    def insights(self, query, lo, hi):
        self.insights_calls += 1
        return self.T.insights(PROFILE, REGION, self.T.LISTENER_GROUP, query, lo, hi, limit=10000)

    def insights_in(self, region, group, query, lo, hi):
        self.insights_calls += 1
        return self.T.insights(PROFILE, region, group, query, lo, hi, limit=10000)

    def pmap(self, fn, items, workers=12):
        with cf.ThreadPoolExecutor(workers) as ex:
            return list(ex.map(fn, items))

    def metrics(self, queries, lo, hi):
        """{id: {bin start epoch: value}} of get-metric-data queries, batched 450 to a call."""
        out = {}
        for i in range(0, len(queries), 450):
            r = self.T.aws(PROFILE, "cloudwatch", "get-metric-data", "--region", REGION, "--start-time", iso(lo), "--end-time", iso(hi),
                           "--metric-data-queries", json.dumps(queries[i:i + 450]), "--scan-by", "TimestampAscending")
            for res in r["MetricDataResults"]:
                d = out.setdefault(res["Id"], {})
                for t, v in zip(res["Timestamps"], res["Values"]):
                    d[int(parse(t))] = v
        return out

    def group_created(self):
        """The listener log group's creation time (epoch s): Insights refuses a window that starts before it."""
        r = self.T.aws(PROFILE, "logs", "describe-log-groups", "--region", REGION, "--log-group-name-prefix", self.T.LISTENER_GROUP)
        return max(int(g["creationTime"] / 1000) + 1 for g in r["logGroups"] if g["logGroupName"] == self.T.LISTENER_GROUP)

    def sets(self, lo, hi):
        r = self.T.aws(PROFILE, "cloudwatch", "list-metrics", "--region", REGION, "--namespace", NS, "--metric-name", "Machines")
        return sorted(d["Value"] for m in r["Metrics"] for d in m["Dimensions"] if d["Name"] == "Set")


def metric_query(i, name, stat, set_name=None):
    dims = [{"Name": "Set", "Value": set_name}] if set_name else []
    return {"Id": i, "MetricStat": {"Metric": {"Namespace": NS, "MetricName": name, "Dimensions": dims}, "Period": BIN, "Stat": stat}}


def day_pieces(lo, hi):
    out, t = [], lo
    while t < hi:
        nxt = min(hi, (t // 86400 + 1) * 86400)
        out.append((t, nxt))
        t = nxt
    return out


def fetch_jobs(rd, lo, hi):
    """Per (set, five-minute bin): n jobs that ran, billable minutes, busy_usd, the job wall behind it, usd (the machine's whole life), jobs with busy_usd.
    One Insights query pair a UTC day (the windows run in parallel); a duplicate job.record (a completion redelivered after a listener restart) is counted and removed."""
    served = 'filter msg="tl" and ev="job.record" and wall_ms > 0 | stats count(*) as n, sum(ceil(wall_ms/60000)) as bm by set, bin(5m) as b'
    priced = ('filter msg="tl" and ev="job.record" and wall_ms > 0 and ispresent(busy_usd) | stats count(*) as nb, sum(busy_usd) as busy, '
              'sum(wall_ms) as wall, sum(usd) as life by set, bin(5m) as b')
    dup = ('filter msg="tl" and ev="job.record" and wall_ms > 0 | stats count(*) as c, sum(ceil(wall_ms/60000)) as bm, earliest(ceil(wall_ms/60000)) as bm1 by set, job '
           '| filter c > 1 | stats sum(c - 1) as extra, sum(bm - bm1) as extra_bm by set')
    tasks = []
    for a, b in day_pieces(lo, hi):
        tasks += [("served", a, b), ("priced", a, b)]
        t = a
        while t < b:  # six-hour windows keep the per-job grouping under Insights' 10,000 groups
            tasks.append(("dup", t, min(b, t + 21600)))
            t += 21600
    queries = {"served": served, "priced": priced, "dup": dup}
    results = rd.pmap(lambda t: (t[0], rd.insights(queries[t[0]], t[1], t[2])), tasks)
    bins = collections.defaultdict(lambda: collections.defaultdict(float))
    dups = collections.defaultdict(lambda: [0.0, 0.0])
    for kind, rows in results:
        for r in rows:
            if kind == "dup":
                dups[r["set"]][0] += f(r, "extra")
                dups[r["set"]][1] += f(r, "extra_bm")
                continue
            b = int(parse(r["b"].replace(" ", "T")[:19] + "Z"))
            d = bins[(r["set"], b)]
            for k in ("n", "bm", "nb", "busy", "wall", "life"):
                d[k] += f(r, k)
    return bins, dups


def fetch_spot_rates(rd, lo, hi):
    """{(set, type): {hour start: [busy_usd, wall hours]}} of the spot machines' job.records: spend.go prices a spot machine at its AZ/type's EC2 spot price now
    (DescribeSpotPriceHistory) plus the volumes and IPv4, and busy_usd / wall hours of a record is that price."""
    q = ('filter msg="tl" and ev="job.record" and wall_ms > 0 and ispresent(busy_usd) and lifecycle = "spot" | stats sum(busy_usd) as busy, sum(wall_ms) as wall '
         'by set, type, bin(1h) as hr')
    out = collections.defaultdict(dict)
    for rows in rd.pmap(lambda w: rd.insights(q, w[0], w[1]), day_pieces(lo, hi)):
        for r in rows:
            h = int(parse(r["hr"].replace(" ", "T")[:19] + "Z"))
            out[(r["set"], r["type"])][h] = [f(r, "busy"), f(r, "wall") / 3.6e6]
    return out


def fetch_machines(rd, lo, hi):
    """[(set, type, lifecycle, launched, ended or None)] of the machines launched in [lo, hi): machine.launched, and the earlier of machine.ended (the listener asked EC2 to terminate
    it) and poweroff (boot.sh powered it off) for the same inst; a machine with neither is taken as alive for the pool's max_age_hours (8), or to hi if sooner. Three-hour windows keep the rows under Insights' 10,000."""
    q = 'filter msg="tl" and ev in ["machine.launched", "machine.ended", "poweroff"] | fields ev, inst, set, type, lifecycle, t_ms'
    wins, t = [], lo
    while t < hi:
        wins.append((t, min(hi, t + 10800)))
        t += 10800
    launched, ended = {}, {}
    for rows in rd.pmap(lambda w: rd.insights(q, w[0], w[1]), wins):
        for r in rows:
            t_s = f(r, "t_ms") / 1000
            if r["ev"] == "machine.launched":
                launched.setdefault(r["inst"], (r["set"], r["type"], r["lifecycle"], t_s))
            elif r["inst"] not in ended or t_s < ended[r["inst"]]:
                ended[r["inst"]] = t_s
    return [(st, ty, lc, a, ended.get(i, a + MAX_AGE_S)) for i, (st, ty, lc, a) in launched.items() if a >= lo]


def alive_mix(machines, lo, hi):
    """{(set, bin): {(type, lifecycle): machine-seconds alive in the bin}} over [lo, hi): a machine is alive from its launch to its end (to hi when no end was seen)."""
    mix = collections.defaultdict(lambda: collections.defaultdict(float))
    for st, ty, lc, a, e in machines:
        e = hi if e is None else min(e, hi)
        t = max(a, lo)
        while t < e:
            b = grid(t)
            nxt = min(e, b + BIN)
            mix[(st, b)][(ty, lc)] += nxt - t
            t = nxt
    return mix


def fetch_gauges(rd, sets, lo, hi):
    """Per set and bin: [machine sum, publishes, asleep sum]: the listener's per-minute gauges summed over each five minutes and the count of its publishes.
    A dispatch set's Machines is published twice a cycle under the same Set (once by the classic loop at 0 while the set was both), so a mean over
    Machines' own samples is halved; Heartbeat, published once a cycle, counts the cycles."""
    qs, ids = [], {}
    for s in sets:
        for kind, name in (("m", "Machines"), ("h", "HibernatedMachines")):
            i = f"q{len(qs)}"
            ids[i] = (kind, s)
            qs.append(metric_query(i, name, "Sum", s))
    qs.append(metric_query("hb", "Heartbeat", "SampleCount"))
    qs.append(metric_query("st", "SpendTodayUSD", "Maximum"))
    qs.append(metric_query("sp", "SpendPerHourUSD", "Average"))
    r = rd.metrics(qs, lo, hi)
    g = {s: {} for s in sets}
    for i, (kind, s) in ids.items():
        for t, v in r.get(i, {}).items():
            g[s].setdefault(t, [0.0, 0.0, 0.0])[{"m": 0, "h": 2}[kind]] = v
    for s in sets:
        for t, slot in g[s].items():
            slot[1] = r["hb"].get(t, 0.0)
    return g, r.get("st", {}), r.get("sp", {})


# ---------------------------------------------------------------------------------------------------------------------
# the model
# ---------------------------------------------------------------------------------------------------------------------

def awake_rates(sets, jobbins, lo, hi):
    """{set: {hour start: awake $/h}}: busy_usd over wall hours of the records of the hour and the hours before and after, then the nearest hour's, then spend.go's on-demand rate."""
    out = {}
    hours = list(range(lo // 3600 * 3600, hi + 3600, 3600))
    for s in sets:
        per = collections.defaultdict(lambda: [0.0, 0.0])
        for (set_name, b), d in jobbins.items():
            if set_name == s and d["wall"] > 0:
                p = per[b // 3600 * 3600]
                p[0] += d["busy"]
                p[1] += d["wall"] / 3.6e6
        r = {}
        for h in hours:
            busy = sum(per[x][0] for x in (h - 3600, h, h + 3600) if x in per)
            wall = sum(per[x][1] for x in (h - 3600, h, h + 3600) if x in per)
            if wall >= 0.02 and busy > 0:
                r[h] = busy / wall
        known = sorted(r)
        filled = {}
        for h in hours:
            if h in r:
                filled[h] = (r[h], "records")
            elif known:
                near = min(known, key=lambda k: abs(k - h))
                filled[h] = (r[near], "nearest")
            else:
                filled[h] = (od_rate(s), "formula")
        out[s] = filled
    return out


def attribute(sets, gauges, rates, lo, hi):
    """{set: {awake_usd, hib_usd, awake_mh, asleep_mh, rate_sources}} over [lo, hi): each five-minute bin weighted by its overlap with the window."""
    res = {}
    for s in sets:
        a = h = amh = hmh = 0.0
        src = collections.Counter()
        for t, (msum, cnt, hsum) in gauges[s].items():
            w = (min(hi, t + BIN) - max(lo, t)) / BIN
            if w <= 0 or cnt <= 0:
                continue
            hours = BIN / 3600 * w
            asleep = hsum / cnt
            awake = msum / cnt - asleep
            rate, how = rates[s][t // 3600 * 3600]
            a += awake * rate * hours
            h += asleep * hib_rate(s) * hours
            amh += awake * hours
            hmh += asleep * hours
            src[how] += awake * hours
        res[s] = {"awake_usd": a, "hib_usd": h, "awake_mh": amh, "asleep_mh": hmh, "rate_source": dict(src)}
    return res


def spot_rate(spot, s, typ, hour):
    """A spot machine's $/h: the (set, type)'s busy rate over the hours around, then the nearest hour's; None with no record of that type (spend.go then prices it on demand)."""
    per = spot.get((s, typ))
    if not per:
        return None
    near = [h for h in per if abs(h - hour) <= 3600 and per[h][1] > 0]
    if near and sum(per[h][1] for h in near) >= 0.01:
        return sum(per[h][0] for h in near) / sum(per[h][1] for h in near), "records"
    h = min((h for h in per if per[h][1] > 0), key=lambda h: abs(h - hour), default=None)
    return (per[h][0] / per[h][1], "nearest") if h is not None else None


def attribute_list(sets, gauges, rates, mix, spot, lo, hi):
    """{set: {...}} the same awake machine-hours as attribute(), priced by the type mix of the machines alive: on demand at the type's list price plus the volumes and
    IPv4, spot at its real price (spot_rate; a type with no record at spend.go's on-demand estimate). Also priced at what the listener charges (0.155 x vCPUs on demand),
    to compare with the records-priced column. A bin with no machine alive in the timeline keeps the set's records rate."""
    res = {}
    for s in sets:
        list_usd = lis_usd = 0.0
        mh = collections.Counter()
        notes = collections.Counter()
        alive_h = gauge_h = 0.0
        for t, (msum, cnt, hsum) in gauges[s].items():
            w = (min(hi, t + BIN) - max(lo, t)) / BIN
            if w <= 0 or cnt <= 0:
                continue
            hours = BIN / 3600 * w
            awake = msum / cnt - hsum / cnt
            gauge_h += msum / cnt * hours
            hour = t // 3600 * 3600
            m = mix.get((s, t))
            total = sum(m.values()) if m else 0.0
            alive_h += total / BIN * hours
            if total <= 0:
                r = rates[s][hour][0]
                list_usd += awake * r * hours
                lis_usd += awake * r * hours
                mh[("unmixed", "-")] += awake * hours
                continue
            for (ty, lc), secs in m.items():
                share = awake * hours * secs / total
                if lc == "spot":
                    sr = spot_rate(spot, s, ty, hour)
                    rate = sr[0] if sr else od_rate(s)
                    notes["spot priced by " + (sr[1] if sr else "on-demand estimate")] += share
                    lrate = rate
                elif ty in LIST_OD:
                    rate, lrate = LIST_OD[ty] + volume_extras(s), od_rate(s)
                else:
                    rate = lrate = od_rate(s)
                    notes["on-demand type not in the list-price table"] += share
                list_usd += share * rate
                lis_usd += share * lrate
                mh[(ty, lc)] += share
        res[s] = {"list_awake_usd": list_usd, "listener_mix_usd": lis_usd, "mh_by_type": mh, "notes": notes, "alive_h": alive_h, "gauge_h": gauge_h}
    return res


def window_report(sets, gauges, rates, jobbins, dups, lo, hi, listener_usd, mix=None, spot=None):
    spend = attribute(sets, gauges, rates, lo, hi)
    lp = attribute_list(sets, gauges, rates, mix or {}, spot or {}, lo, hi)
    rows = {}
    for s in sorted(set(sets) | {k[0] for k in jobbins}):
        agg = collections.defaultdict(float)
        for (set_name, b), d in jobbins.items():
            if set_name == s and lo <= b + BIN and b < hi:
                for k, v in d.items():
                    agg[k] += v
        sp = spend.get(s, {"awake_usd": 0.0, "hib_usd": 0.0, "awake_mh": 0.0, "asleep_mh": 0.0, "rate_source": {}})
        extra_n, extra_bm = dups.get(s, (0.0, 0.0))
        n, bm = agg["n"] - extra_n, agg["bm"] - extra_bm
        total = sp["awake_usd"] + sp["hib_usd"]  # listener-priced: spend.go's prices, which the listener's SpendTodayUSD holds
        busy = agg["busy"]
        bs = bm * vcpus(s) * BLACKSMITH_USD_PER_VCPU_MIN
        lq = lp.get(s, {"list_awake_usd": 0.0, "listener_mix_usd": 0.0, "mh_by_type": collections.Counter(), "notes": collections.Counter(), "alive_h": 0.0, "gauge_h": 0.0})
        have_mix = bool(mix)
        list_total = lq["list_awake_usd"] + sp["hib_usd"] if have_mix else total  # list-priced: what the machines cost at their types' prices
        scale = lq["list_awake_usd"] / sp["awake_usd"] if have_mix and sp["awake_usd"] > 0 else 1.0
        busy_list = busy * scale
        mh_total = sum(lq["mh_by_type"].values())
        rows[s] = {"set": s, "vcpus": vcpus(s), "jobs": int(n), "billed_min": int(bm), "aws_usd": total, "busy_usd": busy, "hibernated_usd": sp["hib_usd"],
                   "idle_usd": max(0.0, total - busy - sp["hib_usd"]), "job_life_usd": agg["life"], "blacksmith_usd": bs,
                   "aws_per_job": total / n if n else None, "blacksmith_per_job": bs / n if n else None,
                   "ratio": total / bs if bs else None, "rate_source": sp["rate_source"], "awake_machine_h": sp["awake_mh"], "asleep_machine_h": sp["asleep_mh"],
                   "listener_priced_usd": total, "list_priced_usd": list_total, "list_over_listener": list_total / total if total else None,
                   "list_idle_usd": max(0.0, list_total - busy_list - sp["hib_usd"]), "list_per_job": list_total / n if n else None,
                   "list_ratio": list_total / bs if bs else None, "listener_mix_usd": lq["listener_mix_usd"] + sp["hib_usd"],
                   "machine_hours_by_type": {f"{ty} {lc}": {"hours": round(h, 2), "share": round(h / mh_total, 4) if mh_total else 0.0} for (ty, lc), h in sorted(lq["mh_by_type"].items(), key=lambda kv: -kv[1])},
                   "pricing_notes": {k: round(v, 1) for k, v in lq["notes"].items()}, "alive_machine_h": lq["alive_h"], "gauge_machine_h": lq["gauge_h"]}
    tot = collections.defaultdict(float)
    for r in rows.values():
        for k in ("jobs", "billed_min", "aws_usd", "busy_usd", "hibernated_usd", "idle_usd", "job_life_usd", "blacksmith_usd", "listener_priced_usd", "list_priced_usd", "list_idle_usd",
                  "listener_mix_usd", "alive_machine_h", "gauge_machine_h"):
            tot[k] += r[k]
    tot = dict(tot)
    tot["jobs"] = int(tot["jobs"])
    tot.update({"set": "TOTAL", "aws_per_job": tot["aws_usd"] / tot["jobs"] if tot["jobs"] else None,
                "blacksmith_per_job": tot["blacksmith_usd"] / tot["jobs"] if tot["jobs"] else None,
                "ratio": tot["aws_usd"] / tot["blacksmith_usd"] if tot["blacksmith_usd"] else None,
                "list_over_listener": tot["list_priced_usd"] / tot["aws_usd"] if tot["aws_usd"] else None,
                "list_per_job": tot["list_priced_usd"] / tot["jobs"] if tot["jobs"] else None,
                "list_ratio": tot["list_priced_usd"] / tot["blacksmith_usd"] if tot["blacksmith_usd"] else None})
    return {"lo": iso(lo), "hi": iso(hi), "listener_usd": listener_usd, "attributed_over_listener": tot["aws_usd"] / listener_usd if listener_usd else None, "sets": rows, "total": tot}


def listener_spend(sp, lo, hi):
    """The listener's own spend over [lo, hi): SpendPerHourUSD's five-minute means x hours, bins weighted by overlap (gate.py's spend_over, per bin)."""
    return sum(v * (min(hi, t + BIN) - max(lo, t)) / 3600 for t, v in sp.items() if min(hi, t + BIN) > max(lo, t))


def day_end_spend(st, day_lo, day_hi):
    """SpendTodayUSD's last value of the UTC day (its end-of-day total): the maximum of the day's points."""
    vals = [(t, v) for t, v in st.items() if day_lo <= t < day_hi]
    return (max(v for _, v in vals), max(t for t, _ in vals)) if vals else (None, None)



# ---------------------------------------------------------------------------------------------------------------------
# the split: idle, reserve EBS, refill and turnover, cold boot, busy
# ---------------------------------------------------------------------------------------------------------------------

PARTS = ("idle", "reserve_ebs", "refill", "cold_boot", "busy")
PART_LABEL = {"idle": "idle", "reserve_ebs": "reserve EBS", "refill": "refill", "cold_boot": "cold boot", "busy": "busy"}
LOOKBACK_S = 3 * 3600  # a machine of the window may have been launched this long before it: job.record's launched to start_time reached 1.3 h on Nov 28
LIFE_EVENTS = '["machine.launched", "warm.ready", "job.got", "machine.ended", "poweroff", "job.record"]'
LIFE_FIELDS = "eid, ev, inst, set, type, lifecycle, step, t_ms, offset_ms, dur_ms, wall_ms, warm, launched, queue_time, start_time, finish_time, job"
EC2_REGIONS = ("us-east-1", "us-east-2")
SPLIT_MAX_S = 36 * 3600  # a longer window (the 7-day one) prints no split: its lifecycle events are a few hundred Logs Insights queries


def fetch_lifecycle(rd, lo, hi):
    """The lifecycle events (LIFE_EVENTS) of every machine in [lo, hi), one line of each eid (the log ships at least once), and EC2's own state changes
    (/superci-pull/ec2-state of both regions: pending, running, shutting-down, terminated) as [(inst, state, epoch s)]. Windows of twenty minutes run in parallel."""
    q = f'filter msg="tl" and ev in {LIFE_EVENTS} | fields {LIFE_FIELDS}'
    qe = 'fields time, detail.state as state, `detail.instance-id` as inst'
    tasks, t = [], lo
    while t < hi:
        tasks.append(("tl", None, (t, min(hi, t + 1200))))
        for r in EC2_REGIONS:
            for a in (t, t + 600):
                tasks.append(("ec2", r, (a, min(hi, a + 600))))
        t += 1200
    tasks = [x for x in tasks if x[2][0] < x[2][1]]

    def run(t):
        if t[0] == "tl":
            return "tl", rd.insights(q, t[2][0], t[2][1])
        return "ec2", rd.insights_in(t[1], rd.T.EC2_GROUP, qe, t[2][0], t[2][1])

    seen, rows, states = set(), [], set()
    for kind, rs in rd.pmap(run, tasks):
        for r in rs:
            if kind == "ec2":
                states.add((r["inst"], r["state"], parse(r["time"])))
            elif r.get("eid") not in seen:
                seen.add(r.get("eid"))
                rows.append(r)
    return rows, sorted(states)


def build_machines(rows, states=()):
    """{inst: machine} from lifecycle rows and EC2 state changes. A machine's marks (warm.ready, job.got, poweroff) are moved onto the listener's clock by their offset_ms, as
    timeline.py does. L launch, W warm.ready, JG job.got and A its dur_ms in seconds (awake seconds: boot.sh's agent reads CLOCK_MONOTONIC, which stops while the machine
    hibernates), ended and poweroff, rec the job.record (first of the machine), R2 the second `running` EC2 reports (a hibernated machine's resume: EC2 bills from there),
    hib: launched for the hibernated reserve (step hib-*)."""
    ms = {}
    for r in rows:
        i = r.get("inst")
        if not i:
            continue
        m = ms.setdefault(i, {"inst": i})
        ev = r["ev"]
        t = f(r, "t_ms") / 1000
        if ev in ("warm.ready", "job.got", "poweroff"):
            t += f(r, "offset_ms") / 1000
        if ev == "machine.launched":
            if "L" not in m or t < m["L"]:
                m.update(L=t, set=r["set"], type=r["type"], lifecycle=r["lifecycle"], step=r.get("step", ""))
        elif ev == "warm.ready":
            m["W"] = min(t, m.get("W", t))
        elif ev == "job.got":
            if "JG" not in m or t < m["JG"]:
                m["JG"], m["A"] = t, f(r, "dur_ms") / 1000
        elif ev in ("machine.ended", "poweroff"):
            k = "ended" if ev == "machine.ended" else "poweroff"
            m[k] = min(t, m.get(k, t))
        elif ev == "job.record" and f(r, "wall_ms") > 0 and r.get("start_time") and "rec" not in m:
            m["rec"] = {"start": parse(r["start_time"]), "finish": parse(r["finish_time"]), "queued": parse(r["queue_time"]) if r.get("queue_time") else None,
                        "warm": r.get("warm") in ("1", "true", "True"), "launched": parse(r["launched"]) if r.get("launched") else None,
                        "set": r.get("set"), "type": r.get("type"), "lifecycle": r.get("lifecycle")}
    runs = collections.defaultdict(list)
    for inst, state, t in states:
        if state == "running":
            runs[inst].append(t)
    for i, m in ms.items():
        rec = m.get("rec")
        if "L" not in m and rec and rec["launched"]:  # launched before the lookback: the record says when, and what
            m.update(L=rec["launched"], set=rec["set"], type=rec["type"], lifecycle=rec["lifecycle"], step="")
        if len(runs.get(i, ())) >= 2:
            m["R2"] = sorted(runs[i])[1]
        if m.get("step"):
            m["hib"] = m["step"].startswith("hib-")
            if m["hib"] and "R2" not in m and "W" in m and "JG" in m and (m["JG"] - m["W"]) - m["A"] > 5:  # slept, but EC2's running was not read: awake A seconds before job.got
                m["R2"] = m["JG"] - m["A"]
        elif "W" in m and "JG" in m:  # no launch line: a machine that slept shows its asleep seconds between warm.ready and job.got
            m["hib"] = (m["JG"] - m["W"]) - m["A"] > 5 or "R2" in m
        else:
            m["hib"] = "R2" in m
    return {i: m for i, m in ms.items() if "L" in m}


def split_segments(m, cap=None, tags=False):
    """[(part, t0, t1)] (with tags, [(part, t0, t1, tag)]): the awake (billed) seconds of one machine that its marks and EC2's `running` report, each in one part. Pure.
    A machine is billed from launch to the listener's terminate (machine.ended, EC2's shutting-down within a second of it; poweroff when no ended is seen), except while a
    reserve machine sleeps: from its hibernation (not marked: its time is in the gauge, see split_window) to its resume (R2).
      launch to warm.ready (boot, hydrate, pin): refill for a reserve machine, idle for a running-pool machine (any other step: its boot is the pool's);
      cold boot instead, from launch to the job's start, when the job was queued before the machine launched (job.record warm = false);
      warm.ready to job.got of a machine that did not sleep: idle;
      resume (R2) to the job's start of a reserve machine that slept: idle until the job was queued, cold boot from then (a resume for a waiting job: queue_time to start_time);
      job.got to the job's start (not after a resume), and the job's finish to its end: refill (a one-use machine's turnover);
      start to finish: busy. A machine with no job is idle from its warm.ready (or its R2) to its end."""
    L = m["L"]
    rec = m.get("rec")
    E = m.get("ended", m.get("poweroff"))
    if E is None:
        E = rec["finish"] if rec else L + MAX_AGE_S
    if cap is not None:
        E = min(E, cap)
    segs = []

    def add(part, a, b, tag):
        a, b = max(a, L), min(b, E)
        if b > a:
            segs.append((part, a, b, tag) if tags else (part, a, b))

    W, JG, R2, hib = m.get("W"), m.get("JG"), m.get("R2"), m["hib"]
    if rec and not rec["warm"]:  # launched for a waiting job: launch to the job's start
        add("cold_boot", L, rec["start"], "cold launch, launch to the job's start")
        add("busy", rec["start"], rec["finish"], "job wall")
        add("refill", rec["finish"], E, "turnover: finish to end")
        return segs
    start = rec["start"] if rec else E
    add("refill" if hib else "idle", L, W if W is not None else start, "reserve boot and hydrate, launch to warm.ready" if hib else "pool boot and hydrate, launch to warm.ready")
    if W is not None:
        if hib and R2 is not None:  # slept between warm.ready and R2
            queued = min(max(R2, rec["queued"]), start) if rec and rec["queued"] else start  # no job, or no queue_time: awake and idle to its end (start is E with no job)
            add("idle", R2, queued, "resumed, awake before a job was queued")
            add("cold_boot", queued, start, "resume for a waiting job, queued to start")
        elif hib and JG is None and not rec:  # parked and never resumed: asleep until it ended, no billed second after warm.ready
            pass
        else:
            add("idle", W, JG if JG is not None else start, "awake wait, warm.ready to job.got")
            if rec and JG is not None:
                add("refill", JG, start, "turnover: job.got to start")
    elif hib and R2 is not None:
        add("idle", R2, start, "resumed, awake before a job was queued")
    if rec:
        add("busy", start, rec["finish"], "job wall")
        add("refill", rec["finish"], E, "turnover: finish to end")
    return segs


def list_rate(spot, s, ty, lc, hour):
    """A machine's awake $/h at list price, as attribute_list prices it: spot at its real price (the set's records of the type), on demand at LIST_OD plus the volumes."""
    if lc == "spot":
        sr = spot_rate(spot, s, ty, hour)
        return sr[0] if sr else od_rate(s)
    if ty in LIST_OD:
        return LIST_OD[ty] + volume_extras(s)
    return od_rate(s)


def split_seconds(machines, lo, hi):
    """{(set, part, tag, type, lifecycle, hour start): seconds} of the machines' billed segments inside [lo, hi]."""
    secs = collections.defaultdict(float)
    for m in machines.values():
        for part, a, b, tag in split_segments(m, hi, tags=True):
            a, b = max(a, lo), min(b, hi)
            t = a
            while t < b:
                h = int(t // 3600 * 3600)
                nxt = min(b, h + 3600)
                secs[(m["set"], part, tag, m["type"], m["lifecycle"], h)] += nxt - t
                t = nxt
    return secs


def split_window(rep, machines, spot, lo, hi):
    """{set: {part: $, ..., hours, notes}} of a window_report's list-priced totals, over [lo, hi]. The parts sum to each set's list-priced total.
    reserve EBS is the asleep volumes (the gauge); the others come from the machines' segments priced at list, and what the gauge's awake spend holds beyond them
    (hibernating and resuming, which no mark sees) joins refill in a set that keeps a reserve; where the marks account for more than the gauge, the measured parts scale down."""
    secs = split_seconds(machines, lo, hi)
    out = {}
    for s, r in rep["sets"].items():
        parts = dict.fromkeys(PARTS, 0.0)
        hours = dict.fromkeys(PARTS, 0.0)
        detail = collections.defaultdict(float)
        for (st, part, tag, ty, lc, h), x in secs.items():
            if st == s:
                usd = x / 3600 * list_rate(spot, s, ty, lc, h)
                parts[part] += usd
                hours[part] += x / 3600
                detail[f"{part}: {tag}"] += usd
        total = r["list_priced_usd"]
        ebs = r["hibernated_usd"]
        awake = total - ebs  # the gauge's awake machine-hours at list price
        measured = sum(parts[p] for p in PARTS if p != "reserve_ebs")
        resid = awake - measured
        has_reserve = any(m["hib"] and m["set"] == s for m in machines.values())
        scale = 1.0
        if resid >= 0:
            parts["refill" if has_reserve else "idle"] += resid
            detail["refill: hibernating until the gauge lists it asleep (unmarked, estimated)" if has_reserve else "idle: unmarked awake machines (estimated)"] += resid
        else:
            scale = awake / measured if measured > 0 else 0.0
            for p in PARTS:
                if p != "reserve_ebs":
                    parts[p] *= scale
            for k in detail:
                detail[k] *= scale
        parts["reserve_ebs"] = ebs
        detail["reserve_ebs: asleep volumes (gauge)"] = ebs
        mean = awake / r["awake_machine_h"] if r["awake_machine_h"] > 0 else 0.0
        out[s] = {"usd": parts, "hours": hours, "detail_usd": dict(detail), "total_usd": total, "awake_usd": awake, "measured_usd": measured, "unmarked_usd": resid,
                  "unmarked_h": resid / mean if mean else 0.0, "scale": scale, "unmarked_to": ("refill" if has_reserve else "idle") if resid >= 0 else "scaled down",
                  "gauge_awake_h": r["awake_machine_h"], "marked_awake_h": sum(hours.values()), "busy_usd_records": r["busy_usd"]}
    tot = dict.fromkeys(PARTS, 0.0)
    for v in out.values():
        for p in PARTS:
            tot[p] += v["usd"][p]
    out["TOTAL"] = {"usd": tot, "total_usd": sum(v["total_usd"] for k, v in out.items() if k != "TOTAL"),
                    "unmarked_usd": sum(v["unmarked_usd"] for k, v in out.items() if k != "TOTAL")}
    return out


def split_line(label, name, v):
    tot = sum(v["usd"].values())
    if tot < 0.005:
        return None
    parts = ", ".join(f"{PART_LABEL[p]} ${v['usd'][p]:.2f} ({100 * v['usd'][p] / tot:.0f}%)" for p in PARTS)
    return f"{name} split {label}: {parts}"


# ---------------------------------------------------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------------------------------------------------

def pct(x, tot):
    return f"{100 * x / tot:.0f}%" if tot > 0 else "0%"


def fmt(r, label):
    if not r["jobs"] and r["aws_usd"] < 0.005:
        return None
    lper = f"${r['list_per_job']:.4f}/job" if r["list_per_job"] is not None else "n/a"
    per = f"${r['aws_per_job']:.4f}/job" if r["aws_per_job"] is not None else "n/a"
    bs = f"${r['blacksmith_per_job']:.4f}/job" if r["blacksmith_per_job"] is not None else "n/a"
    lr = f"{r['list_ratio']:.2f}x" if r["list_ratio"] is not None else "n/a"
    ratio = f"{r['ratio']:.2f}x" if r["ratio"] is not None else "n/a"
    hib = r["hibernated_usd"] / r["list_priced_usd"] if r["list_priced_usd"] > 0 else 0
    return (f"{label}: AWS list-priced ${r['list_priced_usd']:.2f} over {r['jobs']} jobs = {lper} (idle {pct(r['list_idle_usd'], r['list_priced_usd'])}, hibernated {100 * hib:.0f}%)"
            f" | listener-priced ${r['aws_usd']:.2f} = {per} | Blacksmith billed ${r['blacksmith_usd']:.2f} = {bs}"
            f" | ratio list-priced {lr} (listener-priced {ratio})")


def mh_lines(wins):
    out = []
    for n, w in wins.items():
        for s, r in sorted(w["sets"].items()):
            if r["machine_hours_by_type"]:
                parts = ", ".join(f"{k} {v['hours']:.1f} h ({100 * v['share']:.0f}%)" for k, v in r["machine_hours_by_type"].items())
                out.append(f"machine-hours {s} {n}: {parts}")
    return out


def build_parser():
    p = argparse.ArgumentParser(description="superci cost ship gate: total AWS $/job against Blacksmith's billed $/job, read-only")
    p.add_argument("--timeline", dest="timeline_dir", default=None, help="directory with timeline.py and apptoken.py (default: pull/tools/timeline beside this tool)")
    p.add_argument("--days", type=int, default=7, help="rolling window in days (default 7)")
    p.add_argument("--today", action="store_true", help="only today, since 00:00Z")
    p.add_argument("--json", action="store_true", help="print JSON, not lines")
    p.add_argument("--recon", action="store_true", help="per UTC day, the per-set totals against the listener's SpendTodayUSD end-of-day value")
    p.add_argument("--window", nargs=2, metavar=("LO", "HI"), help="one more window (UTC ISO times), as the gate's window line")
    p.add_argument("--priced-from", metavar="ISO", help="when the listener's per-type pricing was released: after it the listener-priced and list-priced columns should agree, and a gap over 2%% is flagged (exit 3)")
    p.add_argument("--json-out", metavar="FILE", help="also write the JSON (what --json prints) to FILE, whichever way the lines print")
    p.add_argument("--skip-split", action="store_true", help="do not read the machines' lifecycle events and print no split lines (the split reads a few hundred Logs Insights queries over 7 days)")
    p.add_argument("--hand-check", type=int, default=0, metavar="N", help="print N of the window's jobs with their minutes and Blacksmith price")
    return p


def compute(a, T=None):
    """(out, flagged): every window's report (out["windows"]: today, the rolling a.days and a --window), the split of each window of SPLIT_MAX_S or less
    (out["split"]), the recon and the priced-from check, from parsed arguments. Reads only; prints nothing."""
    started = time.time()
    T = T or load_timeline(a.timeline_dir)
    rd = Reader(T)
    now = time.time()
    hi = grid(now)  # the last whole bin
    today_lo = int(now // 86400 * 86400)
    lo7 = grid(now - a.days * 86400) if not a.today else today_lo
    extra = [parse(x) for x in a.window] if a.window else None
    fetch_lo = max(rd.group_created() // BIN * BIN + BIN, min([lo7, today_lo] + ([int(extra[0]) // BIN * BIN] if extra else [])))
    sets = rd.sets(fetch_lo, hi)
    gauges, st, sp = fetch_gauges(rd, sets, fetch_lo, hi + BIN)
    jobbins, dups = fetch_jobs(rd, fetch_lo, hi + BIN)
    first_job = min((b for (s, b) in jobbins), default=None)
    first_gauge = min((t for s in sets for t in gauges[s]), default=None)
    rates = awake_rates(sets, jobbins, fetch_lo, hi + BIN)
    spot = fetch_spot_rates(rd, fetch_lo, hi + BIN)
    mlo = max(fetch_lo, (first_job if first_job is not None else fetch_lo) - 6 * 3600)  # six hours before the first record: machines already alive then
    machines = fetch_machines(rd, mlo, hi + BIN)
    mix = alive_mix(machines, mlo, hi + BIN)
    notes = []
    out = {"now": iso(now), "sets": sets}

    def window(label, lo, hi_):
        eff = lo
        if first_job is not None and first_job > lo:
            eff = first_job
        if first_gauge is not None and first_gauge > eff:
            eff = first_gauge
        if eff > lo:
            notes.append(f"{label}: asked from {iso(lo)}, but the first job.record is at {iso(first_job)} and the first machine gauge at {iso(first_gauge)}; read from {iso(eff)}")
        rep = window_report(sets, gauges, rates, jobbins, dups, eff, hi_, listener_spend(sp, eff, hi_), mix, spot)
        rep["requested_lo"] = iso(lo)
        return rep

    wins = {"today": window("today", today_lo, hi)}
    if not a.today:
        wins[f"{a.days}d"] = window(f"{a.days}d", lo7, hi)
    if extra:
        # its own job query over exactly [LO, HI]: a five-minute bin at an edge then holds only the window's records (gate.py counts the records written in it)
        wjobs, wdups = fetch_jobs(rd, int(extra[0]), int(extra[1]))
        wins["window"] = window_report(sets, gauges, rates, wjobs, wdups, int(extra[0]), int(extra[1]), listener_spend(sp, int(extra[0]), int(extra[1])), mix, spot)
        wins["window"]["requested_lo"] = iso(extra[0])
    out["windows"] = wins
    if not a.skip_split and wins:
        short = {n: w for n, w in wins.items() if parse(w["hi"]) - parse(w["lo"]) <= SPLIT_MAX_S}
        out["split_skipped"] = sorted(wins.keys() - short.keys())
        wlo = {n: parse(w["lo"]) for n, w in short.items()}
        whi = {n: parse(w["hi"]) for n, w in short.items()}
        life_rows, ec2_states = fetch_lifecycle(rd, int(min(wlo.values())) - LOOKBACK_S, int(max(whi.values())) + 1800)
        lifes = build_machines(life_rows, ec2_states)
        out["split"] = {n: split_window(w, lifes, spot, wlo[n], whi[n]) for n, w in short.items()}
        out["split_machines"] = len(lifes)
    if a.recon:
        days = []
        for d_lo, d_hi in day_pieces(fetch_lo // 86400 * 86400, hi + BIN):
            d_hi = min(d_hi, hi)
            end_usd, at = day_end_spend(st, d_lo, d_hi)
            if end_usd is None:
                continue
            at_end = at + BIN
            rep = window_report(sets, gauges, rates, jobbins, dups, d_lo, min(d_hi, at_end), 0.0, mix if d_lo >= mlo else None, spot)
            days.append({"day": iso(d_lo)[:10], "through": iso(min(d_hi, at_end)), "spend_today_usd": end_usd, "per_set_usd": {k: v["aws_usd"] for k, v in rep["sets"].items() if v["aws_usd"] >= 0.005},
                         "sum_usd": rep["total"]["aws_usd"], "sum_list_usd": rep["total"]["list_priced_usd"] if d_lo >= mlo else None, "diff_pct": 100 * (rep["total"]["aws_usd"] / end_usd - 1) if end_usd else None,
                         "listener_spend_per_hour_usd": listener_spend(sp, d_lo, min(d_hi, at_end)), "job_life_usd": rep["total"]["job_life_usd"],
                         "awake_priced_by": {k: round(sum(v["rate_source"].get(k, 0.0) for v in rep["sets"].values()), 1) for k in ("records", "nearest", "formula")},
                         "jobs": int(rep["total"]["jobs"]), "job_records": sum(v["jobs"] for v in rep["sets"].values())})
        out["recon"] = days
    if a.hand_check:
        rows = rd.insights('filter msg="tl" and ev="job.record" and wall_ms > 0 | fields set, job, name, wall_ms, start_time, finish_time | sort wall_ms asc',
                           max(today_lo, hi - 3 * 3600), hi)
        # jobs spread over the wall-time order, shortest to longest, so the minute rounding is checked at both ends
        pick = [rows[round(i * (len(rows) - 1) / max(1, a.hand_check - 1))] for i in range(a.hand_check)] if rows else []
        out["hand_check"] = [{"set": r["set"], "job": r["job"], "name": r["name"], "start": r["start_time"], "finish": r["finish_time"], "wall_ms": int(r["wall_ms"]),
                              "wall_s": int(r["wall_ms"]) / 1000, "billed_min": math.ceil(int(r["wall_ms"]) / 60000), "vcpus": vcpus(r["set"]),
                              "blacksmith_usd": math.ceil(int(r["wall_ms"]) / 60000) * vcpus(r["set"]) * BLACKSMITH_USD_PER_VCPU_MIN} for r in pick]
    flagged = False
    if a.priced_from:
        pf = parse(a.priced_from)
        chk = {"priced_from": iso(pf), "gap_limit_pct": 2.0}
        if pf >= hi:
            chk["status"] = "not reached: the release time is after the last whole bin, nothing to check yet"
        else:
            lo_c = max(int(pf), first_job or 0, first_gauge or 0)
            rep = window_report(sets, gauges, rates, jobbins, dups, lo_c, hi, listener_spend(sp, lo_c, hi), mix, spot)
            chk.update({"lo": iso(lo_c), "hi": iso(hi), "sets": {}})
            for name, r in list(rep["sets"].items()) + [("TOTAL", rep["total"])]:
                if r["listener_priced_usd"] >= 1.0:
                    gap = 100 * (r["list_priced_usd"] / r["listener_priced_usd"] - 1)
                    chk["sets"][name] = {"listener_priced_usd": r["listener_priced_usd"], "list_priced_usd": r["list_priced_usd"], "gap_pct": gap, "flag": abs(gap) > 2.0}
            flagged = any(v["flag"] for v in chk["sets"].values())
            chk["status"] = "FLAG: list-priced and listener-priced differ by more than 2%" if flagged else "ok: within 2%"
        out["priced_from_check"] = chk
    out["notes"] = notes
    out["seconds"] = round(time.time() - started, 1)
    out["insights_queries"] = rd.insights_calls
    return out, flagged


def main(argv=None):
    a = build_parser().parse_args(argv)
    T = load_timeline(a.timeline_dir)
    ensure_credentials(T)
    out, flagged = compute(a, T)
    wins, notes = out["windows"], out["notes"]
    if a.json_out:
        with open(a.json_out, "w") as fh:
            json.dump(out, fh, indent=1, default=str)
    if a.json:
        print(json.dumps(out, indent=1, default=str))
        return 3 if flagged else 0
    names = list(wins)
    for s in sorted({s for w in wins.values() for s in w["sets"]}) + ["TOTAL"]:
        parts = []
        for n in names:
            r = wins[n]["total"] if s == "TOTAL" else wins[n]["sets"].get(s)
            line = fmt(r, f"{n}") if r else None
            if line:
                parts.append(line)
        if parts:
            print(f"{s} " + " ; ".join(parts))
    for line in mh_lines(wins):
        print(line)
    for n in out.get("split_skipped", []):
        print(f"split {n}: not computed (the window is over {SPLIT_MAX_S // 3600} h: the split reads every machine's events)")
    for n, sp_ in out.get("split", {}).items():
        for name in sorted(k for k in sp_ if k != "TOTAL") + ["TOTAL"]:
            line = split_line(n, name, sp_[name])
            if line:
                print(line)
    for n in notes:
        print("note:", n)
    for n in names:
        w = wins[n]
        print(f"# {n}: {w['lo']} to {w['hi']}; the listener's own spend over it ${w['listener_usd']:.2f} (SpendPerHourUSD), attributed ${w['total']['aws_usd']:.2f}"
              + (f" ({100 * (w['attributed_over_listener'] - 1):+.1f}%)" if w["attributed_over_listener"] else ""))
    if a.recon:
        print("day recon (per-set attribution summed vs SpendTodayUSD end of day):")
        for d in out["recon"]:
            print(f"  {d['day']} to {d['through']}: sets ${d['sum_usd']:.2f} vs SpendTodayUSD ${d['spend_today_usd']:.2f} ({d['diff_pct']:+.2f}%)"
              + (f"; list-priced ${d['sum_list_usd']:.2f}" if d["sum_list_usd"] is not None else "") + f"; jobs {d['jobs']}; job.record usd ${d['job_life_usd']:.2f}; awake machine-hours priced by {d['awake_priced_by']}")
    for h in out.get("hand_check", []):
        print(f"  hand: {h['set']} {h['job']} {h['wall_s']:.1f}s -> {h['billed_min']} min x {h['vcpus']} vCPU x $0.002 = ${h['blacksmith_usd']:.3f}")
    chk = out.get("priced_from_check")
    if chk:
        print(f"priced-from {chk['priced_from']}: {chk['status']}")
        for name, v in chk.get("sets", {}).items():
            print(f"  {name}: list-priced ${v['list_priced_usd']:.2f} vs listener-priced ${v['listener_priced_usd']:.2f} ({v['gap_pct']:+.2f}%){' FLAG' if v['flag'] else ''}")
    print(f"# {out['seconds']} s, {out['insights_queries']} Logs Insights queries")
    return 3 if flagged else 0


if __name__ == "__main__":
    sys.exit(main())
