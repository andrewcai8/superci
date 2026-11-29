#!/usr/bin/env python3
"""stallrep: the Actions runner's "Getting action download info" stalls since a start time, per fleet and superci region.

The coordinator, 19:15Z Nov 28: before the 8cpu burst, report per region the stalled legs out of all of them, for superci
us-east-1 and us-east-2 against Blacksmith over the same window. The re-route of unit-tests@50 requires that superci's stall
rate is not clearly worse than Blacksmith's, by the gate's Fisher one-sided test at its false-rollback rate, and that no single
run decides it.

A leg is one execution of a job: GitHub lists a rerun attempt's untouched jobs again under new ids, with the same runner and
times, and those copies are dropped. On Nov 28 they inflated 11 stalls to 19.

A leg stalled when its log goes silent for over 20 s inside one of its "Set up job" or unnamed `uses:` steps. On Nov 28
every stall was one such silence: the runner's "Getting action download info" call timing out at 100 s ("Failed to resolve
action download info ... timed out after 00:01:40", then a retry), or an action's tarball download ("Download action
repository ...") or an action's own call to GitHub taking 36 to 38 s. The runner fetches actions in "Set up job" for the
job's own and when a composite action's step starts for its nested ones. Blacksmith's setup steps never passed 7 s in the
lane's 2,599 shards that day, and the same rule reads both fleets. So a log is read only for a leg
whose "Set up job" or unnamed `uses:` step ("Run ./.github/actions/x", "Run owner/repo@ref") took over 20 s. A stall takes at
least 30 s (a connect that runs out of retries) and up to 130 s (the 100 s timeout plus a retry). A `uses:` step with its own
`name:` cannot be told from a `run:` step in the jobs listing, so a stall there is missed, on both fleets alike.

A superci leg's region is its machine's, from the listener's job.record (the same run, name and runner, finishing nearest
GitHub's completed_at within 120 s). An unmatched leg is region "?".

The decision compares like with like. Only job families (a leg's name before " (") with legs on both fleets in the window count,
that is the split jobs, and the unit is a run's legs of one family on one fleet. A unit stalled when any of its legs did, so
a run whose legs stalled together counts once. It FAILs at split_excess_p <= FALSE_ROLLBACK_RATE and only with at least 2
stalled superci units, and is NOISE with fewer than 10 units on either fleet.

GitHub reads use the superci App's actions token through apptoken (deploy/ssh.sh to the listener's /github/token; on the listener itself,
SUPERCI_TOKEN_LOCAL=1 asks localhost:8080, as canaryd's units set), which never prints it, and timeline's client: a completed run's jobs are
kept in --cache (gate.py's own cache, so what the gate read costs nothing here) and a leg's verdict in --state, so a round reads only new
runs and logs, and no log is written to disk. No read is made under 1,500 remaining: the budget is asked before the first call and again
every 50 calls of the process (the gate's too, when ready.py runs both), and a round under it stops (ReadFloor) and says so.
The AWS reads are timeline.insights under --profile ci-runners. On the operator's host that profile assumes its role from the host's own
environment keys (credential_source = Environment), so leave those in place; on the listener it is the instance role.
The per-region test (region_line, Round.regions) is the 20 s rule's Fisher test of each superci region against Blacksmith alone, by run
units over the families both ran: the re-route's stall gate (ready.py).

The 5 s rule (--five) is a second count, reported apart; the 20 s rule above is unchanged. A "github event" is a log silence of over
5 s that begins inside a leg's "Set up job" or "Run actions/checkout@..." step, the two steps that talk to GitHub (the runner's action
download info and tarballs, and git fetch). A step that took 5 s or less cannot hold one, so a log is read only for a leg with such a
step over 5 s. The silences of other steps (bun install, tests) are work, not GitHub, and are not counted: the 20 s rule's narrow step set
is why it is clean, and Blacksmith's own tests and installs stay quiet for over 5 s all the time. Per leg a log gives its events, each with
its step kind (setup, checkout) and a class from the line before the silence (download-info, download-repo, git-network, git-local, other),
kept in --state. Counted per bucket: superci us-east-1, superci us-east-2, "superci ?" (a leg the listener has no record of) and Blacksmith
Linux (macOS legs are left out), as legs with an event, events, and events by step kind. The Fisher test is the 20 s rule's decision,
by run units over the families both buckets ran, for us-east-1 and us-east-2 each against Blacksmith and us-east-1 against us-east-2
(is the first worse). A checkout step with its own `name:` cannot be told from a `run:` step in the jobs listing and is missed.
A log the 20 s rule read the same round is read once for both. --five reads stop at --five-reads (default 150) a round, and every read at the
floor above; the legs left are said as unread and read next round.

  stallrep.py --since ISO [--until ISO] [--workflow lint-test-backend.yml ...] [--job GLOB] [--cache DIR] [--state DIR] [--detail FILE]
              [--profile ci-runners] [--five [--five-reads N] [--detail5 FILE]]
prints one line, and with --five a line starting "5s " before it; exit 0, or 2 when no read was possible or the round stopped at the
floor (the line says why).
"""
import argparse
import collections
import contextlib
import fnmatch
import json
import os
import re
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "timeline"))
sys.path.insert(0, HERE)
import timeline as T  # noqa: E402
import gate as G  # noqa: E402

REPO = "Authentic-Intelligence/megpt-mono"
STALL = "Failed to resolve action download info"
SETUP = re.compile(r"^(Set up job|Run (\./\S+|[\w.-]+/[\w./-]+@\S+))$")
MIN_STEP_S = 20.0
GH_STEP = re.compile(r"^(Set up job|Run actions/checkout@\S+)$")
MIN_GH_S = 5.0
FIVE_READS = 150
MIN_REMAINING = 1500
MATCH_S = 120.0
MIN_UNITS = 10
MIN_STALLED_UNITS = 2
REGIONS = ("us-east-1", "us-east-2")  # the superci regions a re-route is judged in, each against Blacksmith


LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) ?(.*)$")


def account(profile):
    """The one account check (timeline.require_ci_runners), before main's first AWS call or GitHub token (deploy/ssh.sh, under the same profile):
    an operator's host may export another account's keys, which beat AWS_PROFILE. ready.py calls collect() in-process after its own check."""
    T.require_ci_runners(["aws", "--profile", profile])


def setup_windows(job, min_s=MIN_STEP_S):
    """[(name, start, end)] of the job's "Set up job" and unnamed `uses:` steps that took over min_s."""
    out = []
    for st in job.get("steps") or []:
        if SETUP.match(st.get("name") or "") and st.get("started_at") and st.get("completed_at"):
            t0, t1 = T.ts(st["started_at"]), T.ts(st["completed_at"])
            if t1 - t0 > min_s:
                out.append((st["name"], t0, t1))
    return out


def stamps(log):
    out = []
    for raw in log.splitlines():
        m = LOG_LINE.match(raw.lstrip("\ufeff"))
        if m:
            frac = m.group(1)[20:-1] if "." in m.group(1) else ""
            out.append((T.ts(m.group(1)[:19] + "Z") + (float("0." + frac) if frac else 0.0), m.group(2)))
    return out


def stall_seconds(log, windows, min_s=MIN_STEP_S):
    """The longest silence over min_s in the job's log that began inside one of its slow setup steps (windows, from
    setup_windows; a second's slack each side, as the listing's stamps are whole seconds), or 0. On Nov 28 each stall was
    one such silence: the runner's "Getting action download info" timing out at 100 s, or an action's tarball download
    ("Download action repository ...") or an action's own call to GitHub taking 36 to 38 s. A failure line with no stamps
    around it counts as the runner's 100 s timeout."""
    lines = stamps(log)
    worst = 0.0
    for (t, _), (u, _) in zip(lines, lines[1:]):
        if u - t > min_s and any(w0 - 1 <= t <= w1 + 1 for _, w0, w1 in windows):
            worst = max(worst, u - t)
    if not worst and not lines and STALL in log:
        worst = 100.0
    return worst


def family(name):
    return (name or "").split(" (", 1)[0]


def slow_setup_step(job, min_s=MIN_STEP_S):
    """The first "Set up job" or unnamed `uses:` step of the job that took over min_s, or None."""
    for st in job.get("steps") or []:
        if SETUP.match(st.get("name") or "") and st.get("started_at") and st.get("completed_at"):
            if T.ts(st["completed_at"]) - T.ts(st["started_at"]) > min_s:
                return st["name"]
    return None


def legs(jobs):
    """One job per execution: a job some runner took and finished, and of a rerun attempt's copies (same run, name, runner, start and end) the first id."""
    seen, out = set(), []
    for j in sorted(jobs, key=lambda j: j["id"]):
        if not (j.get("started_at") and j.get("completed_at") and j.get("runner_name")):
            continue
        k = (j["run_id"], j.get("name"), j["runner_name"], j["started_at"], j["completed_at"])
        if k not in seen:
            seen.add(k)
            out.append(j)
    return out


def region_index(recs):
    by = collections.defaultdict(list)
    for e in recs:
        if e.get("finish_time") and e.get("region"):
            by[(e.get("run"), e.get("name") or "", e.get("runner") or "")].append((T.ts(e["finish_time"]), e["region"]))
    return by


def region_of(job, index):
    done = T.ts(job["completed_at"])
    near = [(abs(f - done), r) for f, r in index.get((job["run_id"], job.get("name") or "", job.get("runner_name") or ""), []) if abs(f - done) <= MATCH_S]
    return min(near)[1] if near else "?"


def bucket(fleet, region):
    return "blacksmith" if fleet == "blacksmith" else f"superci {region}"


def tally(rows):
    """rows: (run, family, fleet, region, stalled) of each leg; stalled is True, False or None (log unread). {bucket: counts}."""
    out = collections.defaultdict(lambda: {"legs": 0, "stalled": 0, "unread": 0, "runs": set(), "stalled_runs": set()})
    for run, fam, fleet, region, stalled in rows:
        b = out[bucket(fleet, region)]
        b["legs"] += 1
        b["runs"].add(run)
        b["unread"] += stalled is None
        if stalled:
            b["stalled"] += 1
            b["stalled_runs"].add(run)
    return out


def decision(rows, alpha=G.FALSE_ROLLBACK_RATE, min_units=MIN_UNITS, min_stalled=MIN_STALLED_UNITS):
    """(verdict, p, superci stalled units, superci units, Blacksmith stalled units, Blacksmith units, families) over the families with legs on both fleets."""
    fleets = collections.defaultdict(set)
    for run, fam, fleet, region, stalled in rows:
        fleets[fam].add(fleet)
    fams = sorted(f for f, fl in fleets.items() if {"superci", "blacksmith"} <= fl)
    units = collections.defaultdict(bool)
    for run, fam, fleet, region, stalled in rows:
        if fam in fams:
            units[(run, fam, fleet)] |= bool(stalled)
    s = [v for (r, f, fl), v in units.items() if fl == "superci"]
    b = [v for (r, f, fl), v in units.items() if fl == "blacksmith"]
    sk, sn, bk, bn = sum(s), len(s), sum(b), len(b)
    p = G.split_excess_p(sk, sn, bk, bn)
    if sn < min_units or bn < min_units:
        verdict = "NOISE"
    else:
        verdict = "FAIL" if p <= alpha and sk >= min_stalled else "PASS"
    return verdict, p, sk, sn, bk, bn, fams


def line(now, since, t, d, read, unread_logs):
    def part(name):
        b = t.get(name)
        if not b:
            return f"{name} 0/0 legs"
        return f"{name} {b['stalled']}/{b['legs']} legs ({len(b['stalled_runs'])}/{len(b['runs'])} runs)" + (f", {b['unread']} logs unread" if b["unread"] else "")
    names = ["superci us-east-1", "superci us-east-2"] + sorted(k for k in t if k.startswith("superci ") and k not in ("superci us-east-1", "superci us-east-2")) + ["blacksmith"]
    verdict, p, sk, sn, bk, bn, fams = d
    return (f"{time.strftime('%H:%M:%SZ', time.gmtime(now))} stalls since {time.strftime('%H:%MZ', time.gmtime(since))}: " + ", ".join(part(n) for n in names)
            + f" | split families {','.join(fams) or 'none'}: superci {sk}/{sn} units stalled, Blacksmith {bk}/{bn}, Fisher one-sided p {p:.3g}: {verdict}"
            + f" (at p <= {G.FALSE_ROLLBACK_RATE:g} with >= {MIN_STALLED_UNITS} stalled superci units; NOISE under {MIN_UNITS} units a fleet) | logs read {read}")


def gh_steps(job):
    """[(kind, start, end)] of every step of the job: kind is "setup" for "Set up job", "checkout" for `actions/checkout`, else None."""
    out = []
    for st in job.get("steps") or []:
        if st.get("started_at") and st.get("completed_at"):
            m = GH_STEP.match(st.get("name") or "")
            out.append((None if not m else "setup" if m.group(1) == "Set up job" else "checkout", T.ts(st["started_at"]), T.ts(st["completed_at"])))
    return out


def gh_windows(job, min_s=MIN_GH_S):
    """[(kind, start, end)] of the job's "Set up job" and `actions/checkout` steps that took over min_s."""
    return [(k, t0, t1) for k, t0, t1 in gh_steps(job) if k and t1 - t0 > min_s]


GIT_NETWORK = re.compile(r"\bgit\b.* (fetch|ls-remote|clone|lfs)\b")


def silence_class(line):
    """What the runner last said before a silence: its action info call or tarball download, a git call to the remote, a local git call."""
    if line.startswith("Getting action download info"):
        return "download-info"
    if line.startswith("Download action repository"):
        return "download-repo"
    if GIT_NETWORK.search(line):
        return "git-network"
    return "git-local" if re.search(r"\bgit\b", line) else "other"


def gh_events(log, steps, min_s=MIN_GH_S):
    """[(kind, seconds, class)] of the log's silences over min_s that began inside a "Set up job" or checkout step. `steps` is every step of
    the job (gh_steps): a silence belongs to the latest-starting step that holds its start (the longest of those starting together; a second's slack each side, as the
    listing's stamps are whole seconds), so the quiet that opens a bun install is not its neighbour checkout's. A failure line with no stamps around
    it is one 100 s event of the runner's info-call timeout."""
    lines = stamps(log)
    out = []
    for (t, said), (u, _) in zip(lines, lines[1:]):
        if u - t > min_s:
            inside = [(w0, w1, kind) for kind, w0, w1 in steps if w0 - 1 <= t <= w1 + 1]
            if inside and max(inside, key=lambda x: x[:2])[2]:  # steps that start in one second: the longest, as Blacksmith's zero-length "Set up job" and "Set up runner" begin with checkout
                out.append((max(inside, key=lambda x: x[:2])[2], u - t, silence_class(said)))
    if not lines and STALL in log:
        out.append(("setup", 100.0, "download-info"))
    return out


def five_rows(jobs, index, events_of):
    """(run, family, fleet, region, events) of each Linux leg of superci and Blacksmith: events is [(kind, seconds, class)] from
    events_of(job, windows) (None for a log it could not read), and [] with no call for a leg with no slow "Set up job" or checkout step."""
    rows = []
    for j in legs(jobs):
        fleet = T.fleet_of(j)
        if fleet not in ("superci", "blacksmith") or any("macos" in l for l in j.get("labels") or []):
            continue
        windows = gh_windows(j)
        rows.append((j["run_id"], family(j["name"]), fleet, region_of(j, index) if fleet == "superci" else "", events_of(j, windows) if windows else []))
    return rows


def tally5(rows):
    """{bucket: {legs, evented, events, unread, by_kind, runs, evented_runs}} of five_rows' rows."""
    out = collections.defaultdict(lambda: {"legs": 0, "evented": 0, "events": 0, "unread": 0, "by_kind": collections.Counter(), "by_class": collections.Counter(), "runs": set(), "evented_runs": set()})
    for run, fam, fleet, region, events in rows:
        b = out[bucket(fleet, region)]
        b["legs"] += 1
        b["runs"].add(run)
        b["unread"] += events is None
        if events:
            b["evented"] += 1
            b["events"] += len(events)
            b["evented_runs"].add(run)
            b["by_kind"].update(k for k, _, _ in events)
            b["by_class"].update(c for _, _, c in events)
    for b in out.values():
        b["by_kind"], b["by_class"] = dict(b["by_kind"]), dict(b["by_class"])
    return out


def decision5(rows, a, b, alpha=G.FALSE_ROLLBACK_RATE, min_units=MIN_UNITS, min_evented=MIN_STALLED_UNITS):
    """decision's test of bucket a (is it worse) against bucket b over the families with legs in both: (verdict, p, a units with an event,
    a units, b units with an event, b units, families). A unit is a run's legs of one family in one bucket."""
    seen = collections.defaultdict(set)
    for run, fam, fleet, region, events in rows:
        seen[fam].add(bucket(fleet, region))
    fams = sorted(f for f, bs in seen.items() if {a, b} <= bs)
    units = collections.defaultdict(bool)
    for run, fam, fleet, region, events in rows:
        if fam in fams and bucket(fleet, region) in (a, b):
            units[(run, fam, bucket(fleet, region))] |= bool(events)
    av = [v for (r, f, bk), v in units.items() if bk == a]
    bv = [v for (r, f, bk), v in units.items() if bk == b]
    ak, an, bk, bn = sum(av), len(av), sum(bv), len(bv)
    p = G.split_excess_p(ak, an, bk, bn)
    if an < min_units or bn < min_units:
        verdict = "NOISE"
    else:
        verdict = "FAIL" if p <= alpha and ak >= min_evented else "PASS"
    return verdict, p, ak, an, bk, bn, fams


FIVE_PAIRS = (("superci us-east-1", "blacksmith"), ("superci us-east-2", "blacksmith"), ("superci us-east-1", "superci us-east-2"))


def line5(now, since, t, rows):
    def part(name):
        b = t.get(name)
        if not b:
            return f"{name} 0/0 legs"
        kinds = ", ".join(f"{k} {n}" for k, n in sorted(b["by_kind"].items()))
        local = b["by_class"].get("git-local", 0)  # the runner's disk after a `git checkout`, not a call to GitHub; counted, said apart
        return (f"{name} {b['evented']}/{b['legs']} legs ({len(b['evented_runs'])}/{len(b['runs'])} runs), {b['events']} events" + (f" ({kinds}" + (f"; {local} after a local git call" if local else "") + ")" if kinds else "")
                + (f", {b['unread']} logs unread" if b["unread"] else ""))
    names = ["superci us-east-1", "superci us-east-2"] + (["superci ?"] if "superci ?" in t else []) + ["blacksmith"]
    tests = []
    for a, b in FIVE_PAIRS:
        verdict, p, ak, an, bk, bn, fams = decision5(rows, a, b)
        tests.append(f"{a.replace('superci ', '')} vs {b.replace('superci ', '')} {ak}/{an} vs {bk}/{bn} units p {p:.3g} {verdict}")
    return (f"5s {time.strftime('%H:%M:%SZ', time.gmtime(now))} github silences over {MIN_GH_S:g} s in Set up job and checkout since {time.strftime('%H:%MZ', time.gmtime(since))}: "
            + ", ".join(part(n) for n in names) + " | Fisher one-sided by run units over the families both ran: " + "; ".join(tests)
            + f" (at p <= {G.FALSE_ROLLBACK_RATE:g} with >= {MIN_STALLED_UNITS} units; NOISE under {MIN_UNITS} units a side)")


def bucket_decision(rows, a, b, alpha=G.FALSE_ROLLBACK_RATE, min_units=MIN_UNITS, min_flagged=MIN_STALLED_UNITS):
    """decision5's test for rows of either rule: (run, family, fleet, region, flag), a unit flagged when any of its legs' flag is truthy (a 20 s stall,
    or a 5 s rule's list of events). The 20 s rule per superci region against Blacksmith is the re-route's stall gate (ready.py)."""
    return decision5(rows, a, b, alpha, min_units, min_flagged)


def region_line(rows, regions=REGIONS):
    """The 20 s rule's Fisher test of each superci region against Blacksmith Linux, as one segment of the line."""
    out = []
    for r in regions:
        verdict, p, ak, an, bk, bn, fams = bucket_decision(rows, f"superci {r}", "blacksmith")
        out.append(f"{r} {ak}/{an} vs blacksmith {bk}/{bn} units p {p:.3g} {verdict}")
    return "per region (20 s rule, families both ran): " + "; ".join(out)


# ---------------------------------------------------------------------------------------------------------------------
# GitHub: the superci App's token, timeline's cached client, and the 1,500-read floor.
# ---------------------------------------------------------------------------------------------------------------------

class ReadFloor(BaseException):
    """The App's token has under MIN_REMAINING core reads left: every further GitHub read of this process stops. A BaseException, so neither the gate's
    `except SystemExit` (one run GitHub would not list is skipped) nor an `except Exception` takes it for a failed read and goes on reading."""


class GitHub:
    """GitHub reads on the superci App's actions token (apptoken.AUTH: deploy/ssh.sh to the listener's /github/token, or localhost:8080 itself with
    SUPERCI_TOKEN_LOCAL=1 on the listener, as canaryd's units set), through timeline's client and its cache of finished answers (the gate's own --cache, so
    a listing the gate read costs nothing here). guarded() counts every call made on AUTH in this process, the gate's too, and asks the token's remaining
    core budget before the first and again every 50 calls: under MIN_REMAINING a read raises ReadFloor and is not made."""
    floor = MIN_REMAINING
    share_tick = 0  # ready.py's run: list each workflow from the gate's shared index (runs)

    def __init__(self, cache, auth=None, floor=MIN_REMAINING, share_tick=0):
        self.auth = auth or T.AUTH
        self.client = T.GitHub(REPO, T.Cache(cache))
        self.cache_dir, self.share_tick = cache, share_tick
        self.floor = floor
        self.calls, self.checked_at, self.left = 0, 0, None
        self._lock = threading.Lock()
        self._gh = self.auth.gh  # the unguarded call: the budget's own question costs no core read

    def remaining(self):
        p = self._gh(["api", "rate_limit", "--jq", ".resources.core.remaining"])
        if p.returncode:
            raise RuntimeError(T.apptoken._clean((p.stderr or p.stdout).strip()[:200]))
        return int(p.stdout.strip())

    def can_read(self):
        """False once the App's remaining budget is under the floor. self.left is the last answer, asked for again every 50 calls."""
        if self.left is None or self.calls - self.checked_at >= 50:
            self.left = self.remaining()
            self.checked_at = self.calls
        return self.left >= self.floor

    @contextlib.contextmanager
    def guarded(self):
        """AUTH's gh, for the block, counts each call and refuses one under the floor (ReadFloor)."""
        def gh(args, exception=None, scope="actions"):
            with self._lock:
                if not self.can_read():
                    raise ReadFloor(f"{self.left} GitHub reads left on the App's token, under the floor of {self.floor}: no more reads this round")
                self.calls += 1
            return self._gh(args, exception=exception, scope=scope)
        before = self.auth.__dict__.get("gh")
        self.auth.gh = gh
        try:
            yield self
        finally:
            if before is None:
                del self.auth.gh  # back to the class's own method
            else:
                self.auth.gh = before

    def runs(self, workflow, lo, hi):
        """The workflow's runs created in [lo, hi]. With share_tick (ready.py's run) and a window up to now, from the gate's one index of the workflow in
        the cache for that tick (gate.listed_runs), so the round lists nothing a gate check of the same run has listed; else a listing of its own."""
        if self.share_tick and hi >= self.share_tick - 60:
            return G.listed_runs(self.client, self.cache_dir, workflow, lo, hi, self.share_tick)
        return G.runs_of(self.client, workflow, lo, hi)

    def jobs(self, runs):
        """{run id: its jobs, every attempt}: gate.jobs_of, then each attempt alone for a run GitHub would not list whole (Nov 28: run 46173775942,
        four attempts, answered 502 to filter=all on every try). A run neither way reads is in the second value, read again next round."""
        got = G.jobs_of(self.client, runs, attempts="all")
        unread = []
        for r in runs:
            if got.get(r["id"]):
                continue
            try:
                got[r["id"]] = [j for n in range(1, int(r.get("run_attempt") or 1) + 1)
                                for j in self.client.api(f"actions/runs/{r['id']}/attempts/{n}/jobs?per_page=100", keep=False)["jobs"]]
            except SystemExit:
                unread.append(r["id"])
        return got, unread

    def log(self, job_id):
        """A job's log, never kept on disk (only its verdict is, in --state). None when GitHub no longer serves it (404, 410)."""
        try:
            return self.client.api(f"actions/jobs/{job_id}/logs", keep=False, raw=True)
        except SystemExit as e:
            if re.search(r"HTTP (404|410)", str(e)):
                return None
            raise RuntimeError(str(e)) from None


# ---------------------------------------------------------------------------------------------------------------------
# A round: the window's legs, their verdicts (kept in --state), the lines.
# ---------------------------------------------------------------------------------------------------------------------

class Round:
    """What one round read: the 20 s rule's rows (run, family, fleet, region, stalled True/False/None), the 5 s rule's (events or None) when asked,
    the logs read and the runs GitHub would not list."""

    def __init__(self, since, until, rows, rows5, read, reads5, unread_runs, calls):
        self.since, self.until, self.rows, self.rows5 = since, until, rows, rows5
        self.read, self.reads5, self.unread_runs, self.calls = read, reads5, unread_runs, calls

    def regions(self, regions=REGIONS):
        """{region: bucket_decision of superci <region> against Blacksmith under the 20 s rule}."""
        return {r: bucket_decision(self.rows, f"superci {r}", "blacksmith") for r in regions}


def load_state(state):
    os.makedirs(state, exist_ok=True)
    try:
        with open(os.path.join(state, "cache.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(state, cache):
    path = os.path.join(state, "cache.json")
    with open(path + ".tmp", "w") as fh:
        json.dump(cache, fh)
    os.replace(path + ".tmp", path)


def collect(gh, profile, since, until, workflows=("lint-test-backend.yml",), job_glob=None, state=None, five=False, five_reads=FIVE_READS,
            detail=None, detail5=None):
    """One round over [since, until]: every completed run of the workflows created in it, every leg (legs) that started in it on superci or Blacksmith,
    the region of each superci leg from the listener's records (Logs Insights, read-only, under `profile`), and a verdict per leg with a slow setup
    step, from its log, kept in `state` so a round reads only new logs. ReadFloor from a read stops the round where it is: the caller says so."""
    cache = load_state(state) if state else {}
    jobs, unread_runs = [], []
    for wf in workflows:
        runs = [r for r in gh.runs(wf, since, until) if r.get("status") == "completed"]
        got, unread = gh.jobs(runs)
        unread_runs += unread
        for js in got.values():
            jobs += js
    mine = [j for j in legs(jobs) if since <= T.ts(j["started_at"]) <= until and T.fleet_of(j) in ("superci", "blacksmith")]
    if job_glob:
        mine = [j for j in mine if fnmatch.fnmatch(j.get("name") or "", job_glob)]
    recs = [json.loads(r["@message"]) for r in T.insights(profile, "us-east-1", T.LISTENER_GROUP, 'fields @message | filter ev = "job.record" and wall_ms > 0',
                                                          since - 600, until + 600)]
    index = region_index(recs)
    held, held5 = cache.setdefault("silence_s", {}), cache.setdefault("gh5", {})
    rows, lines, read = [], [], 0
    try:
        for j in mine:
            fleet = T.fleet_of(j)
            region = region_of(j, index) if fleet == "superci" else ""
            windows, stalled = setup_windows(j), False
            step = windows[0][0] if windows else None
            if step:
                key = str(j["id"])
                if key not in held:
                    try:
                        text = gh.log(j["id"])
                    except RuntimeError:
                        text = None  # a read that failed: unread this round, asked again next round
                        held.pop(key, None)
                    else:
                        held[key] = None if text is None else stall_seconds(text, windows)  # None: a log GitHub no longer serves, said aloud
                        read += text is not None
                        if five and text is not None and key not in held5 and gh_windows(j):  # the same log serves both rules
                            held5[key] = gh_events(text, gh_steps(j))
                secs = held.get(key)
                stalled = None if secs is None else secs > 0
                if stalled is not False:
                    lines.append(f"{j['run_id']}\t{j['id']}\t{j['name']}\t{j['runner_name']}\t{bucket(fleet, region)}\t{j['started_at']}\t{step}\t"
                                 + ("unread" if secs is None else f"stalled {secs:.0f} s"))
            rows.append((j["run_id"], family(j["name"]), fleet, region, stalled))
    finally:
        if state:
            save_state(state, cache)
    rows5, reads5 = None, [0]
    if five:
        def events_of(j, windows):
            key = str(j["id"])
            if key in held5:
                return held5[key]
            if reads5[0] >= five_reads:
                return None  # not kept: read next round
            reads5[0] += 1
            try:
                text = gh.log(j["id"])
            except RuntimeError:
                return None
            held5[key] = None if text is None else gh_events(text, gh_steps(j))
            return held5[key]
        try:
            rows5 = five_rows(mine, index, events_of)
        finally:
            if state:
                save_state(state, cache)
        if detail5:
            with open(detail5, "a") as fh:
                for j in mine:
                    ev = held5.get(str(j["id"]))
                    if ev and T.fleet_of(j) in ("superci", "blacksmith") and not any("macos" in l for l in j.get("labels") or []):
                        fleet = T.fleet_of(j)
                        fh.write(f"{j['run_id']}\t{j['id']}\t{j['name']}\t{j['runner_name']}\t{bucket(fleet, region_of(j, index) if fleet == 'superci' else '')}\t{j['started_at']}\t"
                                 + "; ".join(f"{k} {s:.1f} s {c}" for k, s, c in ev) + "\n")
    if detail and lines:
        with open(detail, "a") as fh:
            fh.write("\n".join(lines) + "\n")
    return Round(since, until, rows, rows5, read, reads5[0], unread_runs, gh.calls)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", required=True)
    ap.add_argument("--until")
    ap.add_argument("--workflow", action="append")
    ap.add_argument("--profile", default="ci-runners", help="AWS profile of the superci account (the listener's records, for each leg's region)")
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/superci-timeline"), help="gate.py's --cache: finished GitHub answers, shared with the gate")
    ap.add_argument("--state", default=os.path.expanduser("~/.cache/superci-stallrep"), help="where each leg's verdict is kept, so a round reads only new logs")
    ap.add_argument("--detail")
    ap.add_argument("--job", help="fnmatch on the job name (default every job)")
    ap.add_argument("--five", action="store_true", help="also count silences over 5 s in Set up job and checkout steps (printed as a line starting '5s ')")
    ap.add_argument("--five-reads", type=int, default=FIVE_READS, help="most logs the 5 s rule reads in a round, beyond those the 20 s rule read")
    ap.add_argument("--detail5", help="append one line per leg with a github event to this file")
    ap.add_argument("--personal-token", action="store_true", help="read GitHub on the shared personal token's budget, not the App's (announced)")
    a = ap.parse_args(argv)
    account(a.profile)
    T.AUTH.personal = a.personal_token
    since, now = T.ts(a.since), time.time()
    until = T.ts(a.until) if a.until else now
    stamp = time.strftime('%H:%M:%SZ', time.gmtime(now))
    try:
        T.AUTH.require()
        gh = GitHub(a.cache)
        if not gh.can_read():
            print(f"{stamp} stalls: skipped, the App's GitHub budget is at {gh.left} (< {MIN_REMAINING})")
            return 2
    except (T.apptoken.AppTokenRefused, RuntimeError) as e:  # no App token, or GitHub unreachable
        print(f"{stamp} stalls: no GitHub read ({type(e).__name__}: {str(e).splitlines()[0][:160]})")
        return 2
    try:
        with gh.guarded():
            r = collect(gh, a.profile, since, until, tuple(a.workflow or ["lint-test-backend.yml"]), a.job, a.state, a.five, a.five_reads, a.detail, a.detail5)
    except ReadFloor as e:
        print(f"{stamp} stalls: stopped, {e} (the verdicts read so far are kept in {a.state})")
        return 2
    if a.five:
        print(line5(until, since, tally5(r.rows5), r.rows5) + f" | logs read {r.reads5} (cap {a.five_reads})")
    print(line(until, since, tally(r.rows), decision(r.rows), r.read, 0) + " | " + region_line(r.rows) + f", GitHub calls {r.calls}"
          + (f", {len(r.unread_runs)} runs unread (GitHub errors)" if r.unread_runs else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
