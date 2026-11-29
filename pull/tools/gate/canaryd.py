#!/usr/bin/env python3
"""canaryd: canary.sh run by the listener's own systemd timers, with its schedule and its verdicts kept on disk.

The canary used to run as a long canary.sh watch in an operator's session; when the session ended, nothing rolled a job back.
On the listener two timers run this instead (deploy/superci-canary*.timer, installed by deploy/canary-install.sh at each release):

  canaryd.py observe       every minute: reads SUPERCI_JOBS and its updated_at on the App's variables token. A key that newly appears
                           (or comes back at another percent) gets SINCE = updated_at, the time of the write that listed it, whoever
                           made it (`canary.sh set`, GitHub's page, a script). A key that leaves is marked unlisted. First of all, each run
                           reads the listener's /state (CANARY_LISTENER_STATE, http://localhost:8080/state): with spend.capped, or any dispatch
                           set stopped, EVERY listed key goes back to Blacksmith in that run, whatever its check's schedule (below).
                           `observe --dry-run [--listener-state FILE|URL] [--jobs-file FILE]` prints that rollback and writes nothing.
  canaryd.py tick          a minute after the last tick ended: runs `ONCE=1 canary.sh SINCE UNTIL ENTRY` for each listed key that is due,
                           one key at a time, and keeps what canary.sh's RESULT line says. A key is due at once when it has had no tick
                           (the first check comes at once), then EVERY seconds after its last tick ended (canary.sh's own sleep).
                           canary.sh keeps every other rule: the 1,500-read floor, a rollback that takes out only that key, a split run
                           with legs on both fleets reported and not rolled back, the App's tokens.
  canaryd.py ready         hourly (superci-canary-ready.timer): ready.py, the readiness check of a re-route, for CANARY_READY_KEYS (comma-separated
                           SUPERCI_JOBS entries; unset: every key the state knows), each over its window here: SINCE to the time it left
                           SUPERCI_JOBS (`until`), or to now while it is listed. Its verdict line, exit and output are kept as the state's `ready`
                           (and so in S3), and published as ReadyVerdict; its cost line (report-only) is kept beside the verdict. Before ready.py it proves
                           the capped rollback: `observe --dry-run --listener-state` on a copy of the live /state with spend.capped true, kept as
                           `cap_proof`. It runs under its own lock, never inside a tick.
  canaryd.py since KEY T [UNTIL]   an operator sets a key's window by hand: SINCE, and the end of a routing that is over (a key routed
                           before this ran: its last routed window, for `ready`).
  canaryd.py status        read-only: the state, each key's last verdict, next check and rollbacks, the last readiness verdict, and the recent results.
                           --s3 reads the copy in S3 from an operator's host (aws --profile ci-runners), --json prints it raw.
  canaryd.py health        what verify-release.sh asks on the listener: both timers active, observe ran within 180 s, a tick ran
                           within 180 s or is running now, and the probe (superci-canary-probe.service: the tick's own user and
                           environment) reached AWS as ci-runners, read the superci-pull- alarms and ran gh.
  canaryd.py probe         that probe: aws sts get-caller-identity, cloudwatch describe-alarms, gh --version; kept in the state.

The state is one JSON file, STATE_DIR/state.json (/var/lib/superci-canary: the root volume, kept across a restart, a crash and a release).
Each change is a transaction under STATE_DIR/state.lock: read, change, write a temporary file, fsync, rename. After each one it is copied to
CANARY_STATE_S3 (s3://superci-pull-243891825325/canary-state/state.json), and a host that has no state.json (a replaced listener) starts
from that copy. A tick marks a key `inflight` before canary.sh runs and clears it in the transaction that keeps the result, so a tick that
dies is found by the next one: what canary.sh's RESULT file holds is kept then (once), and a key still listed is due at once. A second
rollback of the same key cannot happen: canary.sh's rollback reads SUPERCI_JOBS again and finds the key gone.

The disk is the listener's root volume, so the canary keeps its own use of it bounded: gate.py's cache of GitHub answers is GATE_CACHE
(STATE_DIR/gate-cache), pruned each tick to CACHE_DAYS and CACHE_MB; canary.sh's outputs are kept OUT_DAYS; and a tick with under
MIN_FREE_MB free on the volume runs no check (each due key is a tick with no check that says why).

Metrics (namespace superci-pull, us-east-1), from an outbox in the state, so each is sent at least once:
  CanaryRun             1 for each tick
  CanaryRollback        1 for each rollback (dimension Job: the key)
  CanaryRollbackFailed  1 for each rollback GitHub would not take (dimension Job)
  CanaryNoCheckTicks    each tick, each listed key's ticks running with no check (dimension Job); 3 is canary.sh's old notice
  CanaryCapStateUnreadable  1 for each observe that could not read the listener's /state (nothing is rolled back then)
  CanaryPromote         1 for each key a KEEP moved from its split to the whole job (dimension Job)
  ReadyVerdict          each `ready` run that reached a verdict: 1 READY, 0 NOT READY (a run that could not start sends none, and says why in the state)

At about 120 keys from about 50 workflows (the read budget is readmodel.py's):
  - Each key is judged against its own workflow and job: keys.json (keymap.py, built from megpt-mono's workflows) gives canary.sh the workflow,
    job id and leg name. A key whose job is in a reusable workflow with several callers, or that also runs on its own, is judged over the runs of
    all those workflows (keymap.py `legs`; gate.py --also-leg, from GATE_ALSO_LEGS). A key the map does not resolve is not checked or promoted:
    each due tick is a tick with no check that says why.
  - A tick checks its due keys workflow by workflow, and every check of a tick shares one listing of each workflow and each finished run's jobs
    (gate.py --share-tick, through GATE_CACHE). A key is due every readmodel.cadence(N) seconds for N listed keys: EVERY, and 30 s more a key past 30.
  - Before each check the tick asks GitHub's rate limit (no budget counts that ask) and checks nothing more under FLOOR + 50 core reads; gate.py
    stops its own reads there too (--min-remaining).
  - A key at a split whose check says KEEP and `[ramp: ready]` (the gate's rule that each size is judged and passes) is promoted: it is kept
    in the state as due (`promote`), and once the tick has checked every due key of that workflow it writes SUPERCI_JOBS once for every key
    due, from a fresh read: the split's entries of the key become its plain entry. So a promotion is written within minutes of its KEEP, and
    a tick stopped later (a hung check, the unit's time limit) keeps it. The read and the write are made outside the state's lock, so observe
    (and the spend cap's rollback in it) never waits on them. A write that landed and whose record did not (a crash) is found by the next
    fresh read, which then needs no write, so a promotion is written and counted once. A promoted key is checked on as a plain one and can
    still roll back. A due promotion whose key observe sees routed anew (another percent, or taken out) is dropped: it was earned by the old routing.
    `touch STATE_DIR/hold-promotions` (first line: why) holds every promotion; rollbacks, checks and due promotions go on, and `rm` releases them.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import glob
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "timeline"))
import apptoken  # noqa: E402
import keymap  # noqa: E402  (this directory)
import readmodel  # noqa: E402

REPO = "Authentic-Intelligence/megpt-mono"
NAMESPACE = "superci-pull"
REGION = "us-east-1"
PROFILE = "ci-runners"  # on the listener, AWS_CONFIG_FILE gives this profile no keys, so the CLI takes the instance role's
STATE_DIR = os.environ.get("CANARY_STATE", "/var/lib/superci-canary")
STATE_S3 = os.environ.get("CANARY_STATE_S3", "")
CANARY_SH = os.environ.get("CANARY_SH", os.path.join(HERE, "canary.sh"))
CHECK_TIMEOUT = int(os.environ.get("CANARY_CHECK_TIMEOUT", "1800"))  # one gate is about 10 minutes (Nov 28); a hung one is a no-check
RECENT = 200  # results kept in the state for a reporter
OUTBOX = 500  # metric data kept while CloudWatch refuses them, rollbacks apart (those are all kept)
FRESH = 180  # health: seconds within which observe and a tick must have run
OUT_DAYS = 3  # canary.sh's gate outputs are kept this long
CACHE_DAYS = 1  # gate.py's cached GitHub answers are kept this long (a later check reads an older one again)
CACHE_MB = int(os.environ.get("CANARY_CACHE_MB", "2048"))  # and no more than this in all, the oldest dropped first
MIN_FREE_MB = int(os.environ.get("CANARY_MIN_FREE_MB", "3072"))  # under this free on the state's volume, no tick runs a check
ACCOUNT = "243891825325"
WINDOW_HOURS = os.environ.get("CANARY_WINDOW_HOURS", "24")  # a check judges at most the last day of its key's routing (gate.py --window-hours)
READY_PY = os.environ.get("CANARY_READY", os.path.join(HERE, "ready.py"))
READY_TIMEOUT = int(os.environ.get("CANARY_READY_TIMEOUT", "3600"))  # a readiness run reads every key's window; one that hangs past this is stopped


def every():
    e = int(os.environ.get("EVERY", "900"))
    if e < 600:
        raise SystemExit("refusing: EVERY under 600 s spends the shared GitHub read budget")
    return e


def now():
    return time.time()


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(text):
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


# ---------------------------------------------------------------------------------------------------------------------------------
# The state: one file, changed only in a transaction.
# ---------------------------------------------------------------------------------------------------------------------------------

def empty():
    return {"v": 1, "jobs": None, "observe_error": None, "ticked": None, "restored": None, "keys": {}, "outbox": [], "recent": []}


def path(name):
    return os.path.join(STATE_DIR, name)


def gate_cache():
    return os.environ.get("CANARY_GATE_CACHE") or path("gate-cache")


def load(file=None):
    try:
        with open(file or path("state.json")) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def own(p):
    """Run as root (an operator's `since` over SSH), a file takes the state directory's owner, the timers' user, which must still open it."""
    if os.geteuid() == 0:
        st = os.stat(STATE_DIR)
        os.chown(p, st.st_uid, st.st_gid)


def save(state):
    tmp = path(f"state.json.{os.getpid()}")
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    own(tmp)
    os.replace(tmp, path("state.json"))
    d = os.open(STATE_DIR, os.O_RDONLY)
    try:
        os.fsync(d)
    finally:
        os.close(d)


def aws(*args, stdin=None):
    # An `s3 cp` here passes --only-show-errors, never --quiet: --quiet silences the CLI's errors too, and the callers read them
    # (absent() tells S3's 404 from a refusal by that text; with --quiet a first install's missing copy read as a refusal for ever).
    return subprocess.run(["aws", "--profile", PROFILE, *args], input=stdin, capture_output=True, text=True, timeout=60)


class Unready(RuntimeError):
    """This run cannot go on without risk to the state (its copy in S3 unread): it changes nothing, and the timer's next run tries again."""


def absent(stderr):
    """S3 says there is no such object (a 404 to the CLI's HeadObject, NoSuchKey to a GetObject), as opposed to any other failure."""
    return re.search(r"\(404\)|NoSuchKey|Not Found|does not exist", stderr) is not None


def restore():
    """A host with no state.json takes the last copy in S3 (a replaced listener); with neither, the state starts empty. Only S3's own
    answer that there is no copy starts it empty: any other failure (a refused role, a timeout, a throttle) raises Unready, so a replaced
    listener never starts from nothing and then writes that nothing over the copy."""
    state = empty()
    if STATE_S3:
        p = aws("s3", "cp", "--only-show-errors", STATE_S3, "-")
        if p.returncode == 0 and p.stdout.strip():
            state = json.loads(p.stdout)
            state["restored"] = {"at": iso(now()), "from": STATE_S3}
        elif p.returncode and not absent(p.stderr):
            raise Unready(f"no state.json here, and its copy {STATE_S3} could not be read ({p.stderr.strip()[:200]}): nothing done, the next run tries again")
    return state


@contextlib.contextmanager
def transaction():
    """The state under its lock, written back (and copied to S3) when the block ends without an exception."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path("state.lock"), "a") as lock:
        own(path("state.lock"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load() or restore()
        yield state
        state["recent"] = state["recent"][-RECENT:]
        rollbacks = [d for d in state["outbox"] if d["MetricName"].startswith(("CanaryRollback", "CanaryPromote"))]
        state["outbox"] = rollbacks + [d for d in state["outbox"] if d not in rollbacks][-OUTBOX:]
        save(state)
        if STATE_S3:
            p = aws("s3", "cp", "--only-show-errors", path("state.json"), STATE_S3)
            if p.returncode:
                print(f"state not copied to {STATE_S3}: {p.stderr.strip()[:200]}", file=sys.stderr)


def note(state, **event):
    event = {"at": iso(now()), **event}
    state["recent"].append(event)
    print(json.dumps(event, sort_keys=True), flush=True)  # the journal's copy


def metric(state, name, value, key=None):
    datum = {"MetricName": name, "Value": value, "Unit": "Count", "Timestamp": iso(now())}
    if key is not None:
        datum["Dimensions"] = [{"Name": "Job", "Value": key}]
    state["outbox"].append(datum)


INVALID = re.compile(r"InvalidParameter|MissingParameter|ValidationError|Parameter validation failed|Invalid type for parameter|Unknown parameter")


def put(batch):
    return aws("cloudwatch", "put-metric-data", "--region", REGION, "--namespace", NAMESPACE, "--metric-data", json.dumps(batch))


def flush():
    """Sends the outbox; a datum leaves it only once CloudWatch took it, so a crash in between sends it again (at least once). A batch
    CloudWatch refuses is sent again one datum at a time: one it calls invalid is dropped (said in the journal and the state), so it
    blocks no other, and the first other refusal (a throttle, the network) keeps the rest for the next tick."""
    out = list((load() or empty())["outbox"])
    for i in range(0, len(out), 20):
        batch = out[i:i + 20]
        p = put(batch)
        if not p.returncode:
            sent, dropped = batch, []
        else:
            sent, dropped = [], []
            for d in batch:
                q = put([d])
                if not q.returncode:
                    sent.append(d)
                elif INVALID.search(q.stderr):
                    dropped.append((d, q.stderr.strip()[:200]))
                else:
                    print(f"metrics not sent: {q.stderr.strip()[:200]}", file=sys.stderr)
                    break
        with transaction() as state:
            for d in sent + [d for d, _ in dropped]:
                if d in state["outbox"]:
                    state["outbox"].remove(d)
            for d, why in dropped:
                note(state, outcome="metric-dropped", metric=d.get("MetricName"), text=why)
        if len(sent) + len(dropped) < len(batch):
            return


# ---------------------------------------------------------------------------------------------------------------------------------
# observe: SUPERCI_JOBS -> each key's entry, listing and SINCE.
# ---------------------------------------------------------------------------------------------------------------------------------

def entry_of(entries):
    """The entry canary.sh checks for a key: the plain job when it is listed (every run of it is on superci), else its largest split."""
    if any("@" not in e for e in entries):
        return next(e for e in entries if "@" not in e)
    return max(entries, key=lambda e: int(e.split("@")[1]))


def read_jobs():
    """(entries, updated_at) of SUPERCI_JOBS, or (None, None) when it is unset; raises RuntimeError with why when it cannot be read."""
    try:
        p = apptoken.AUTH.gh(["api", f"repos/{REPO}/actions/variables/SUPERCI_JOBS"], scope="variables")
    except apptoken.AppTokenRefused as e:
        raise RuntimeError(str(e).splitlines()[0]) from None
    if p.returncode:
        if "Not Found" in p.stderr:
            return None, None
        raise RuntimeError(apptoken._clean(p.stderr.strip()[:300]))
    got = json.loads(p.stdout)
    return listed_entries(json.loads(got["value"]), "SUPERCI_JOBS", got["value"]), got.get("updated_at") or iso(now())


def listed_entries(value, what, raw):
    """The entries of a parsed SUPERCI_JOBS value: a non-array is an error, non-strings and "*" are dropped."""
    if not isinstance(value, list):
        raise RuntimeError(f"{what} is not a JSON array: {raw[:100]}")
    return [e for e in value if isinstance(e, str) and e != "*"]


def read_jobs_file(path):
    """The entries `observe --dry-run --jobs-file` stands in for SUPERCI_JOBS, parsed as read_jobs parses the variable; RuntimeError with why when unreadable."""
    try:
        with open(path) as fh:
            raw = fh.read()
        value = json.loads(raw)
    except (OSError, ValueError) as e:
        raise RuntimeError(f"cannot read the jobs file {path}: {e}") from None
    return listed_entries(value, f"the jobs file {path}", raw)


def cancel_promotion(state, key, why):
    """A due promotion was earned by the key's routing at its KEEP; once that routing is gone, it is dropped and said."""
    p = (state.get("promote") or {}).pop(key, None)
    if p is not None:
        note(state, key=key, outcome="promote-cancelled", entry=p["entry"], text=why)


def unlist(k):
    """The key leaves SUPERCI_JOBS: its routing's window ends now (`until`, for `ready`), once."""
    if k["listed"]:
        k["until"] = iso(now())
    k["listed"] = False


def apply_jobs(state, entries, updated_at):
    by_key = {}
    for e in entries or []:
        by_key.setdefault(e.split("@")[0], []).append(e)
    first = state["jobs"] is None  # nothing seen before: a key listed now may have been routed before updated_at
    for key, es in sorted(by_key.items()):
        entry = entry_of(es)
        k = state["keys"].get(key)
        if k is not None and k["listed"] and k["entry"] == entry:
            continue
        if k is not None and not k["listed"] and k["last"] is None and k["since_by"].startswith("operator"):
            k["listed"], k["entry"], k["until"] = True, entry, None  # SINCE set by hand before observe saw the key: the operator's SINCE stands
            note(state, key=key, outcome="routed", entry=entry, since=k["since"])
            continue
        if entry != key:  # the plain entry is what the promotion writes (its record may follow this observation); any other is a new routing
            cancel_promotion(state, key, f"routed anew as {entry} before its promotion was written")
        since_by = ("SUPERCI_JOBS updated_at at the first observation: later than the routing if SUPERCI_JOBS was written since; "
                    "set it with canaryd.py since") if first else "SUPERCI_JOBS updated_at: the write that listed it"
        state["keys"][key] = {"entry": entry, "since": updated_at, "since_by": since_by, "listed": True, "until": None, "last": None, "last_check": None,
                              "nocheck": 0, "inflight": (k or {}).get("inflight"), "rollbacks": (k or {}).get("rollbacks", []),
                              "promotions": (k or {}).get("promotions", [])}
        note(state, key=key, outcome="routed", entry=entry, since=updated_at)
    for key, k in state["keys"].items():
        if k["listed"] and key not in by_key:
            unlist(k)
            note(state, key=key, outcome="unrouted", entry=k["entry"])
            cancel_promotion(state, key, f"{key} left SUPERCI_JOBS before its promotion was written")
    state["jobs"] = {"value": entries, "updated_at": updated_at, "at": iso(now())}


# ---------------------------------------------------------------------------------------------------------------------------------
# The listener's spend cap: the soft cap (spend.capped) stops its pool launches and the hard stop (a dispatch set stopped, 110%) fails a
# job still waiting for a machine, so every listed key goes back to Blacksmith in the observe run that sees either, not when a key's
# check comes due or the superci-pull-spend-capped alarm is seen. The write is canary.sh's own `unset` (its token handling and its one
# `variable delete`); the state keeps `cap_inflight` across it, so a run that dies between the write and its record is settled by the
# next one from what SUPERCI_JOBS then says (one rollback, never a second write), as tick's settle does.
# ---------------------------------------------------------------------------------------------------------------------------------

LISTENER_STATE = "http://localhost:8080/state"  # the listener's admin endpoint (pull -admin, 127.0.0.1:8080): this host only
CAP_WRITE_TIMEOUT = 240  # canary.sh unset: 3 token asks of 30 s, then the write; the unit's TimeoutStartSec is 5 min


def read_listener(source):
    """The listener's /state parsed, from a URL (http://...) or a file (a saved copy). RuntimeError with why when it cannot be read or is not a /state."""
    try:
        if source.startswith(("http://", "https://")):
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(source, timeout=float(os.environ.get("CANARY_LISTENER_TIMEOUT", "5"))) as r:
                if r.status != 200:
                    raise RuntimeError(f"{source}: HTTP {r.status}")
                body = r.read(4 * 2**20)
        else:
            with open(source, "rb") as fh:
                body = fh.read(4 * 2**20)
        got = json.loads(body)
    except RuntimeError:
        raise
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{source}: HTTP {e.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise RuntimeError(f"{source}: {type(e).__name__}: {e}"[:250]) from None
    spend = got.get("spend") if isinstance(got, dict) else None
    if not isinstance(spend, dict) or not isinstance(spend.get("capped"), bool) or not isinstance(got.get("dispatch") or [], list):
        raise RuntimeError(f"{source}: not the listener's /state (no spend.capped)")
    return got


def cap_of(got):
    """(capped, the dispatch sets stopped, why): why is empty while neither the soft cap nor the hard stop holds."""
    sp = got["spend"]
    stopped = sorted(str(d.get("set")) for d in got.get("dispatch") or [] if isinstance(d, dict) and d.get("stopped") is True)
    why = []
    if sp["capped"]:
        why.append(f"spend.capped (day {sp.get('day_usd')} of {sp.get('daily_cap')} USD, month {sp.get('month_usd')} of {sp.get('monthly_cap')} USD)")
    if stopped:
        why.append(f"dispatch stopped (past the hard stop): {', '.join(stopped)}")
    return sp["capped"], stopped, "; ".join(why)


def cap_checked(check, unreadable=False):
    """Keeps what this run saw of the listener's /state as state["cap_check"], when it differs from the last (so a quiet minute writes
    nothing); a read that failed is also a datum, each time."""
    old = (load() or {}).get("cap_check") or {}
    same = {k: v for k, v in old.items() if k != "since"} == check
    if same and not unreadable:
        return
    with transaction() as state:
        state["cap_check"] = {**check, "since": old["since"] if same else iso(now())}
        if unreadable:
            metric(state, "CanaryCapStateUnreadable", 1)
            if not same:
                note(state, outcome="cap-state-unreadable", text=check["error"])
                print(f"the listener's /state unread, no rollback: {check['error']}", file=sys.stderr)


def record_capped(state, f, how=""):
    """The rollback `f` (cap_inflight) made, kept once: each key unlisted with its reason, one CanaryRollback each, the marker cleared."""
    t = iso(now())
    for key in f["keys"]:
        k = state["keys"][key]
        unlist(k)
        k["last"] = {"at": t, "outcome": "rollback", "text": f["reason"]}
        k["rollbacks"].append({"at": t, "entry": k["entry"], "line": f["reason"] + how, "before": f["before"], "after": "unset"})
        metric(state, "CanaryRollback", 1, key)
        note(state, key=key, outcome="rollback", text=f["reason"] + how)
    state["cap_rollback"] = {"at": t, "reason": f["reason"], "keys": f["keys"], "before": f["before"]}
    state["cap_inflight"] = None


def settle_capped():
    """An earlier run died between its marker and its record. SUPERCI_JOBS, read now, says what happened: none of its keys listed any more
    is a write that landed (one rollback is kept); else it did not (the marker is dropped and this run decides again). False when it cannot be read."""
    f = (load() or {}).get("cap_inflight")
    if not f:
        return True
    try:
        entries, _ = read_jobs()
    except RuntimeError as e:
        print(f"SUPERCI_JOBS unread, an earlier run's rollback for the spend cap is not settled: {e}", file=sys.stderr)
        return False
    landed = not (keys_of(entries) & set(f["keys"]))
    with transaction() as state:
        if state.get("cap_inflight") == f:
            if landed:
                record_capped(state, f, " [the run that wrote it died before its record; SUPERCI_JOBS has none of its keys now]")
            else:
                state["cap_inflight"] = None
                note(state, outcome="cap-rollback-interrupted", text=f"the run at {f['at']} died before its write landed: {f['reason']}")
    if landed:
        flush()
    return True


def unset_all():
    """canary.sh unset, in its own process group: (exit code, last line of its output); code None when it ran past CAP_WRITE_TIMEOUT and was stopped."""
    env = dict(os.environ)
    env.pop("ON_ROLLBACK", None)
    p = subprocess.Popen(["bash", CANARY_SH, "unset"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=CAP_WRITE_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        return None, f"canary.sh unset ran past {CAP_WRITE_TIMEOUT} s and was stopped"
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return p.returncode, apptoken._clean(lines[-1][:250] if lines else "")


def capped_rollback(source=None, dry_run=False, jobs=None):
    """The first thing each observe run does. Reads the listener's /state; when spend.capped, or any dispatch set is stopped, removes every key
    SUPERCI_JOBS lists with one write, whatever each key's check schedule. An unreadable /state rolls nothing back (a listener that restarts must
    not empty SUPERCI_JOBS): it is kept as cap_check.error and counted. dry_run reads and prints and writes nothing; its exit code is returned.
    A dry run's `jobs` (the entries of --jobs-file) stand in for the read of SUPERCI_JOBS."""
    source = source or os.environ.get("CANARY_LISTENER_STATE") or LISTENER_STATE
    if not dry_run and not settle_capped():
        return None
    try:
        got = read_listener(source)
    except RuntimeError as e:
        if dry_run:
            print(f"DRY RUN: the listener's /state is unreadable, so nothing would be rolled back: {e}")
            return 1
        cap_checked({"capped": None, "stopped": None, "error": str(e)}, unreadable=True)
        return None
    capped, stopped, why = cap_of(got)
    if not dry_run:
        cap_checked({"capped": capped, "stopped": stopped, "error": None})
    if not why:
        if dry_run:
            print(f"DRY RUN: {source}: not capped (spend.capped false, no dispatch set stopped): nothing would be rolled back")
        return 0 if dry_run else None
    try:
        entries, updated_at = (jobs, None) if jobs is not None else read_jobs()
    except RuntimeError as e:
        print(f"{'DRY RUN: ' if dry_run else ''}the spend cap holds ({why}) but SUPERCI_JOBS is unread, so no rollback: {e}", file=sys.stderr)
        return 1 if dry_run else None
    reason = f"the listener's /state: {why}"
    if not entries:
        if dry_run:
            print(f"DRY RUN: {reason}: SUPERCI_JOBS lists nothing (unset): nothing would be rolled back")
        return 0 if dry_run else None
    keys = sorted(keys_of(entries))
    if dry_run:
        by_key = {key: ", ".join(e for e in entries if e.split("@")[0] == key) for key in keys}
        for key in keys:
            print(f"DRY RUN: would roll back {key} ({by_key[key]}): {reason}")
        print(f"DRY RUN: one write, `variable delete SUPERCI_JOBS` (was {json.dumps(entries, separators=(',', ':'))}), and one CanaryRollback metric a key: nothing written")
        return 0
    before = json.dumps(entries, separators=(",", ":"))
    with transaction() as state:
        apply_jobs(state, entries, updated_at)  # the keys are in the state, as this run's own read of SUPERCI_JOBS would have made them
        state["cap_inflight"] = {"at": iso(now()), "reason": reason, "keys": keys, "before": before}
        f = state["cap_inflight"]
    code, last = unset_all()
    if code is None:  # stopped mid-write: the marker stays, and the next run settles it from SUPERCI_JOBS
        print(f"rollback for the spend cap: {last}", file=sys.stderr)
        return None
    with transaction() as state:
        if code == 0:
            record_capped(state, f)
        else:  # canary.sh said ROLLBACK FAILED (no token, GitHub refused): SUPERCI_JOBS is unchanged and the next run tries again
            state["cap_inflight"] = None
            for key in keys:
                metric(state, "CanaryRollbackFailed", 1, key)
                note(state, key=key, outcome="rollback-failed", text=f"{reason}: canary.sh unset exited {code}: {last}")
    flush()
    return None


def observe(dry_run=False, listener=None, jobs_file=None):
    jobs = None
    if jobs_file is not None:
        try:
            jobs = read_jobs_file(jobs_file)
        except RuntimeError as e:
            print(f"DRY RUN: {e}", file=sys.stderr)
            return 1
    rc = capped_rollback(listener, dry_run, jobs)
    if dry_run:
        return rc
    try:
        entries, updated_at = read_jobs()
    except RuntimeError as e:
        with transaction() as state:
            state["observe_error"] = {"at": iso(now()), "why": str(e)}
        print(f"SUPERCI_JOBS unread: {e}", file=sys.stderr)
        return 1
    with transaction() as state:
        state["observe_error"] = None
        apply_jobs(state, entries, updated_at)
    return 0


# ---------------------------------------------------------------------------------------------------------------------------------
# tick: canary.sh once for each due key; its RESULT lines are the key's new state.
# ---------------------------------------------------------------------------------------------------------------------------------

def interval(state):
    """Seconds between two checks of a key: readmodel.cadence of the keys listed (EVERY for a few; it grows with N, see readmodel.py)."""
    return readmodel.cadence(sum(1 for k in state["keys"].values() if k["listed"]), every())


def due(state, t):
    """Listed keys whose check is due at t, the longest waiting first: never ticked, or interval() after the last tick ended."""
    e = interval(state)
    ready = [(k["last"]["at"] if k["last"] else "", key) for key, k in state["keys"].items()
             if k["listed"] and not k["inflight"] and (k["last"] is None or epoch(k["last"]["at"]) + e <= t)]
    return [key for _, key in sorted(ready)]


def results(file, job):
    """The RESULT lines of a job; a line the crash cut short is no line."""
    out = []
    try:
        with open(file) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("job") == job:
                    out.append(r)
    except FileNotFoundError:
        pass
    return out


def keep(state, key, lines, fallback):
    """The key's state from canary.sh's RESULT lines for it. `fallback` is the no-check reason when there are none (canary.sh refused or died)."""
    k = state["keys"][key]
    k["inflight"] = None
    t = iso(now())
    primary = next((r for r in lines if r["outcome"] in ("verdict", "nocheck", "unset", "unlisted")), None)
    after = next((r for r in lines if r["outcome"] in ("rollback", "gone", "rollback-failed")), None)
    if primary is None:
        k["nocheck"] += 1
        k["last"] = {"at": t, "outcome": "nocheck", "text": fallback}
        note(state, key=key, outcome="nocheck", text=fallback, ticks=k["nocheck"])
        return
    if primary["outcome"] == "nocheck":
        k["nocheck"] += 1
        k["last"] = {"at": t, "outcome": "nocheck", "text": primary["text"]}
        note(state, key=key, outcome="nocheck", text=primary["text"], ticks=k["nocheck"])
        return
    k["nocheck"] = 0
    if primary["outcome"] in ("unset", "unlisted"):
        unlist(k)
        k["last"] = {"at": t, "outcome": primary["outcome"], "text": ""}
        note(state, key=key, outcome=primary["outcome"])
        return
    outcome = {"0": "keep", "3": "harm"}.get(primary["exit"], "keep")
    if after is not None:
        outcome = after["outcome"]
    check = {"at": primary["at"], "verdict": primary["text"], "exit": primary["exit"], "out": primary["out"]}
    k["last_check"] = check
    k["last"] = {"at": t, "outcome": outcome, "text": primary["text"]}
    if outcome == "rollback":
        unlist(k)
        k["rollbacks"].append({"at": after["at"], "entry": k["entry"], "line": after["text"], "before": after["before"], "after": after["after"]})
        metric(state, "CanaryRollback", 1, key)
    elif outcome == "gone":
        unlist(k)
    elif outcome == "rollback-failed":
        metric(state, "CanaryRollbackFailed", 1, key)
    elif outcome == "keep" and "@" in k["entry"] and promotable(primary["text"]):
        state.setdefault("promote", {}).setdefault(key, {"entry": k["entry"], "at": primary["at"], "verdict": primary["text"][:300]})
    if "@" in k["entry"] and not (outcome == "keep" and promotable(primary["text"])):  # any other verdict (a failed rollback among them) ends a promotion a hold left due
        cancel_promotion(state, key, "its latest check is not [ramp: ready]")
    note(state, key=key, outcome=outcome, text=(after or primary)["text"], out=primary["out"])


def promotable(verdict):
    """Whether a split's KEEP moves it to the whole job: the gate judged each machine size of it and none failed (gate.py's ramp row, `[ramp: ready]`).
    A KEEP short of runs (a window too young to judge) keeps the split."""
    return "[ramp: ready]" in verdict


def promoted(entries, keys):
    """SUPERCI_JOBS with every entry of each of `keys` (a split at any percent) replaced by its plain entry, where the first of them stood."""
    out = []
    for e in entries:
        key = e.split("@")[0]
        if key in keys:
            e = key
        if e not in out:
            out.append(e)
    return out


def write_jobs(entries):
    """One write of SUPERCI_JOBS on the App's variables token. None when it landed, else why."""
    try:
        p = apptoken.AUTH.gh(["variable", "set", "SUPERCI_JOBS", "-R", REPO, "--body", json.dumps(entries)], scope="variables")
    except apptoken.AppTokenRefused as e:
        return str(e).splitlines()[0]
    return apptoken._clean(p.stderr.strip()[:300]) if p.returncode else None


HOLD_FILE = "hold-promotions"


def hold_file_reason():
    """Why an operator holds promotions, or None: STATE_DIR/hold-promotions exists (a dangling link too). Its first line, cleaned of control characters
    and cut at 300, is the reason shown. Read at each call, so removing the file releases them at once; one that cannot be read still holds."""
    where = path(HOLD_FILE)
    if not os.path.lexists(where):
        return None
    try:
        with open(where, errors="replace") as fh:
            why = fh.readline(300)
    except OSError as e:
        why = f"unreadable: {e}"
    why = "".join(c for c in why if c.isprintable()).strip()
    return f"{where}: {why or 'no reason given'}"


def held(state):
    """Why promotions wait, or None: the spend cap's rollback is in flight (cap_inflight) or the last observe saw the cap (cap_check), or an
    operator's hold-promotions file is in STATE_DIR. A hold stops only the write of a promotion: checks, rollbacks and due promotions go on."""
    cap = state.get("cap_check") or {}
    if state.get("cap_inflight") or cap.get("capped") or cap.get("stopped"):
        return "the listener's spend cap holds (observe rolls every key back)"
    return hold_file_reason()


def promote():
    """Writes the promotions due (state["promote"]) in one write of SUPERCI_JOBS, then records each. SUPERCI_JOBS is read and written outside
    the state's lock, so observe, whose spend-cap rollback must not queue behind a slow token or write, never waits on a promotion; only tick
    calls this, under its own lock, so two promotions never run at once.
    - A cap holds them back: cap_inflight (the cap's rollback marked and not yet recorded) or the cap the last observe saw (cap_check), read
      before the read and again just before the write. A rollback marked in the seconds the write is in flight may be overtaken by it; the
      next observe, a minute later, sees the cap still holding and the keys listed and rolls them back again, as it would a hand write.
    - Derived from a fresh read each time, so it converges wherever a run stopped: a key already plain needs no write and is recorded (a
      crash between the write and its record writes once and records once); a key gone from SUPERCI_JOBS (rolled back, or taken out by hand)
      is not promoted, and its due promotion is dropped and said; a read or write that fails leaves them due for the next call.
    - The record is made under the lock against the state as it is then: a promotion observe dropped meanwhile (apply_jobs: the key was
      routed anew) is not recorded."""
    s = load() or empty()
    due_now = dict(s.get("promote") or {})
    if not due_now:
        return
    if held(s):
        print(f"{len(due_now)} promotions wait: {held(s)}", file=sys.stderr)
        return
    try:
        entries, _ = read_jobs()
    except RuntimeError as e:
        print(f"SUPERCI_JOBS unread, {len(due_now)} promotions wait: {e}", file=sys.stderr)
        return
    entries = entries or []
    listed = keys_of(entries)
    after = promoted(entries, set(due_now) & listed)
    why = None
    if after != entries:
        s = load() or empty()  # observe may have marked the cap's rollback, or dropped a promotion, while SUPERCI_JOBS was read
        if held(s):
            print(f"{len(due_now)} promotions wait: {held(s)}", file=sys.stderr)
            return
        due_now = {key: p for key, p in due_now.items() if (s.get("promote") or {}).get(key) == p}
        after = promoted(entries, set(due_now) & listed)
        why = write_jobs(after) if after != entries else None
    with transaction() as state:
        for key, p in due_now.items():
            if (state.get("promote") or {}).get(key) != p:  # observe dropped it during the write: the key was routed anew
                continue
            if why is not None:
                note(state, key=key, outcome="promote-failed", text=why)
                continue
            del state["promote"][key]
            if key not in listed:
                note(state, key=key, outcome="promote-dropped", text=f"{key} left SUPERCI_JOBS before its promotion was written", entry=p["entry"])
                continue
            state["keys"][key].setdefault("promotions", []).append({"at": iso(now()), "entry": p["entry"], "verdict": p["verdict"], "before": entries, "after": after})
            metric(state, "CanaryPromote", 1, key)
            note(state, key=key, outcome="promoted", entry=p["entry"], text=p["verdict"])


def budget_left():
    """The App's core reads left (GET /rate_limit, which no budget counts), or None when GitHub would not say."""
    try:
        p = apptoken.AUTH.gh(["api", "rate_limit", "--jq", ".resources.core.remaining"])
    except apptoken.AppTokenRefused:
        return None
    return int(p.stdout.strip()) if not p.returncode and p.stdout.strip().isdigit() else None


def targets(state, keys):
    """The due keys a tick checks, workflow by workflow (the workflow of the longest-waiting key first), so the checks of a workflow follow
    one another and share its listing; each key's keys.json target is kept in the state, and an unresolved key is a tick with no check."""
    km, order = keymap.load(), {}
    for key in keys:
        target, why = keymap.resolve(key, km)
        k = state["keys"][key]
        k["target"] = target
        if target is None:
            keep(state, key, [], f"no check: {why}")
            continue
        order.setdefault(target["workflow"], []).append(key)
    return [key for wf in order for key in order[wf]]


def keys_of(entries):
    return {e.split("@")[0] for e in entries or []}


def settle_harm(state, key, k, lines, how):
    """canary.sh said harm and wrote no rollback line: it stopped somewhere in the rollback. SUPERCI_JOBS, read now, says what happened.
    - The key is still listed: the write did not land. No verdict is kept, so the key is due at once and checked (and rolled back) again.
    - The read fails: unknown, the same as listed. A rollback is never recorded on a read that did not answer.
    - The variable holds other keys and not this one: the rollback's write landed. One rollback is kept.
    - The variable is unset: canary.sh deletes it only when this key was the last one listed. When the last observation listed others too,
      canary.sh would have written them back, so the delete is someone else's (`canary.sh unset`, GitHub's page): the key is gone, no rollback."""
    verdict = next(r for r in lines if r["outcome"] == "verdict" and r["exit"] == "3")
    try:
        entries, _ = read_jobs()
    except RuntimeError as e:
        print(f"SUPERCI_JOBS unread after a check of {key} stopped in its rollback ({e}): no verdict kept, checked again at once", file=sys.stderr)
        return [r for r in lines if r["outcome"] != "verdict"]
    if entries is not None and key in keys_of(entries):
        return [r for r in lines if r["outcome"] != "verdict"]
    observed = (state.get("jobs") or {}).get("value") or []
    if entries is None and keys_of(observed) - {key}:
        return lines + [{"at": iso(now()), "outcome": "gone", "job": k["entry"], "before": " ".join(observed) + " (observed)", "after": "unset",
                         "text": f"{verdict['text']} [{how} in its rollback; SUPERCI_JOBS is now unset, which this rollback would not write "
                                 f"while it listed {sorted(keys_of(observed) - {key})}: not a rollback of the canary's]", "exit": "3", "out": verdict["out"]}]
    return lines + [{"at": iso(now()), "outcome": "rollback", "job": k["entry"], "before": " ".join(observed) + " (observed)",
                     "after": json.dumps(entries) if entries is not None else "unset",
                     "text": f"{verdict['text']} [{how} during this rollback; the key is gone from SUPERCI_JOBS]", "exit": "3", "out": verdict["out"]}]


def settle(state, key, why, how="the tick died"):
    """A key whose check ended without its result being kept (the tick died, or the check was stopped at CHECK_TIMEOUT): inflight is
    cleared in this write, so it is settled once.
    - canary.sh wrote its lines: they are kept as if the check had finished (a harm with no rollback line goes through settle_harm).
    - it wrote none: a tick with no check (`why`), and the key stays due (its last tick is unchanged), so it is checked at once."""
    k = state["keys"][key]
    lines = results(k["inflight"]["result"], k["entry"])
    harm = any(r["outcome"] == "verdict" and r["exit"] == "3" for r in lines)
    ended = any(r["outcome"] in ("rollback", "gone", "rollback-failed") for r in lines)
    if harm and not ended:
        lines = settle_harm(state, key, k, lines, how)
    if lines:
        keep(state, key, lines, why)
        return
    k["inflight"] = None
    k["nocheck"] += 1
    note(state, key=key, outcome="interrupted", text=why, ticks=k["nocheck"])


def recover(state):
    """Keys a tick that died left inflight (a restart, a crash, a release, a host replaced)."""
    for key, k in state["keys"].items():
        f = k.get("inflight")
        if f:
            settle(state, key, f"the tick that ran its check at {f['at']} ended before a verdict (a restart, a crash or a release); checked again at once")


def run_check(key, k, result, log, tick_at=0):
    """canary.sh, one tick of one key, in its own process group (a timeout kills the gate with it). (exit code, stderr tail)."""
    e = every()
    # GATE_CACHE: gate.py's GitHub answers go where prune() bounds them. SUPERCI_TIMELINE_LEGACY=0: the timeline never rebuilds launches from
    # CloudTrail, which this role may not read (and whose LookupEvents is rate-limited): the gate's verdict reads no timeline row.
    env = dict(os.environ, ONCE="1", RESULT=result, LOG=path("out"), EVERY=str(e), GATE_CACHE=gate_cache(), SUPERCI_TIMELINE_LEGACY="0")
    t = k.get("target") or {}
    if t:  # the key's own workflow and job (keymap.py), the tick it shares its reads in, the window it judges
        env.update(WORKFLOW=t["workflow"], GATE_JOB=t["job"], GATE_JOB_NAME=t["name"], GATE_SHARE_TICK=str(int(tick_at)), GATE_WINDOW_HOURS=WINDOW_HOURS)
        env["GATE_ALSO_LEGS"] = "\n".join(f"{wf}={name}" for wf, name in keymap.legs(t)[1:])
        env["GATE_BARE_NAME"] = t.get("bare", "") if len(keymap.legs(t)) > 1 else ""  # a job whose legs are in several workflows' runs: the gate lists them all
    env.pop("ON_ROLLBACK", None)
    env.pop("STOP_ON_ROLLBACK", None)
    argv = ["bash", CANARY_SH, k["since"], iso(now() + e), k["entry"]]
    with open(log, "w") as out:
        p = subprocess.Popen(argv, env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = p.wait(timeout=CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            return None, f"the check ran past {CHECK_TIMEOUT} s and was stopped ({log}); checked again at once"
    with open(log) as fh:
        tail = [line.strip() for line in fh if line.strip()]
    why = next((line for line in tail if line.startswith("refusing")), tail[-1] if tail else "")
    return code, apptoken._clean(f"canary.sh exited {code}: {why[:250]} ({log})")


def prune():
    """canary.sh's outputs past OUT_DAYS; gate.py's cache past CACHE_DAYS, then its oldest entries until it is under CACHE_MB."""
    cut = now() - OUT_DAYS * 86400
    for f in glob.glob(path("out/*")):
        if os.path.getmtime(f) < cut:
            if os.path.isdir(f) and not os.path.islink(f):
                shutil.rmtree(f, ignore_errors=True)  # a ready run's out/ready-<stamp>/
            else:
                os.remove(f)
    shutil.rmtree(path(".cache/superci-timeline"), ignore_errors=True)  # gate.py's default under HOME, before the cache had a place of its own
    cut, kept = now() - CACHE_DAYS * 86400, []
    with contextlib.suppress(FileNotFoundError), os.scandir(gate_cache()) as it:
        for f in it:
            with contextlib.suppress(FileNotFoundError):
                st = f.stat()
                if st.st_mtime < cut:
                    os.remove(f.path)
                else:
                    kept.append((st.st_mtime, st.st_size, f.path))
    total = sum(size for _, size, _ in kept)
    for _, size, f in sorted(kept):
        if total <= CACHE_MB * 2**20:
            break
        with contextlib.suppress(FileNotFoundError):
            os.remove(f)
        total -= size


def free_mb():
    st = os.statvfs(STATE_DIR)
    return st.f_bavail * st.f_frsize // 2**20


def tick():
    os.makedirs(path("out"), exist_ok=True)
    with open(path("tick.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("a tick is running", file=sys.stderr)
            return 0
        start = now()
        prune()
        free = free_mb()
        with transaction() as state:
            state["ticked"] = {"at": iso(start), "done": None, "every": every()}
            recover(state)
            keys = targets(state, due(state, start))
            if free < MIN_FREE_MB:  # the listener needs the volume more than a check does
                for key in keys:
                    keep(state, key, [], f"refusing: {free} MB free on {STATE_DIR}'s volume, under the canary's floor of {MIN_FREE_MB} MB "
                                         f"(CANARY_MIN_FREE_MB): no check, so the listener keeps its disk")
                keys = []
            group = {key: (state["keys"][key].get("target") or {}).get("workflow") for key in keys}
        promote()  # promotions an earlier tick left due (a cap that held them, a failed write, a tick stopped before it wrote them)
        for i, key in enumerate(keys):
            left = budget_left()
            if left is not None and left < readmodel.FLOOR + 50:
                with transaction() as state:
                    for rest in keys[i:]:
                        if rest in due(state, now()):
                            keep(state, rest, [], f"skipped, {left} GitHub reads left: the canary keeps {readmodel.FLOOR} (and 50 a check may take before gate.py asks again)")
                break
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now())) + f"-{time.time_ns() % 10**9:09d}"  # a file of its own per run
            safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in key)
            result, log = path(f"out/result-{safe}-{stamp}.jsonl"), path(f"out/run-{safe}-{stamp}.log")
            with transaction() as state:
                k = state["keys"][key]
                entry = None
                if key in due(state, now()):  # else observe unlisted it, or an operator changed it, since the tick began
                    k["inflight"] = {"at": iso(now()), "result": result, "log": log}
                    entry = dict(k)
            if entry is not None:
                code, why = run_check(key, entry, result, log, start)
                with transaction() as state:
                    if code is None:  # stopped at CHECK_TIMEOUT: whatever it wrote, or did to SUPERCI_JOBS, is settled as a dead tick's is
                        settle(state, key, why, f"the check was stopped at {CHECK_TIMEOUT} s")
                    else:
                        keep(state, key, results(result, entry["entry"]), why)
            if i + 1 == len(keys) or group[keys[i + 1]] != group[key]:
                promote()  # this workflow's checks are done: its promotions go in one write now, not after every other workflow's checks
        promote()  # a tick the read floor cut short: what its last workflow marked
        with transaction() as state:
            state["ticked"]["done"] = iso(now())
            metric(state, "CanaryRun", 1)
            for key, k in sorted(state["keys"].items()):
                if k["listed"]:
                    metric(state, "CanaryNoCheckTicks", k["nocheck"], key)
        flush()
        prune()
    return 0


# ---------------------------------------------------------------------------------------------------------------------------------
# The operator's commands.
# ---------------------------------------------------------------------------------------------------------------------------------

def since(key, when, until=None):
    epoch(when)  # refuses anything but YYYY-MM-DDTHH:MM:SSZ
    if until is not None and epoch(until) <= epoch(when):
        raise SystemExit(f"refusing: UNTIL {until} is not after SINCE {when}")
    entry, key = key, key.split("@")[0]
    with transaction() as state:
        k = state["keys"].get(key)
        if k is None:
            k = state["keys"][key] = {"entry": entry, "since": when, "since_by": "", "listed": False, "until": None, "last": None, "last_check": None,
                                      "nocheck": 0, "inflight": None, "rollbacks": []}
        k["since"], k["since_by"] = when, f"operator, {iso(now())}"
        if until is not None:
            k["until"] = until
        note(state, key=key, outcome="since", since=when, **({"until": until} if until else {}))
    return 0


# ---------------------------------------------------------------------------------------------------------------------------------
# ready: the readiness check of a re-route, hourly, its verdict kept and published.
# ---------------------------------------------------------------------------------------------------------------------------------

def ready_args(state):
    """(keys, windows) ready.py is asked about: CANARY_READY_KEYS, else every key the state knows whose routed window is known: listed now, left
    with an `until`, or given its SINCE by hand before observe saw it (judged to now). A key observe saw leave before `until` was kept has no known
    end, so it is judged only when named, up to its last outcome. Each key's window is its SINCE to its `until` (the routing is over) or to now.
    A key named that the state does not know has no window: its gates fail, said by ready.py."""
    named = [e.strip() for e in (os.environ.get("CANARY_READY_KEYS") or "").split(",") if e.strip()]
    known = lambda k: k["listed"] or k.get("until") or (k.get("last") is None and str(k.get("since_by", "")).startswith("operator"))
    keys = named or [k["entry"] for _, k in sorted(state["keys"].items()) if known(k)]
    windows = []
    for entry in keys:
        k = state["keys"].get(entry.split("@")[0])
        if k is None or not k.get("since"):
            continue
        until = None if k["listed"] else (k.get("until") or (k.get("last") or {}).get("at"))
        windows.append(f"{entry}={k['since']}" + (f"..{until}" if until else ""))
    return keys, windows


CAP_PROOF_TIMEOUT = 120  # the dry run reads /state and SUPERCI_JOBS (one GitHub read) and writes nothing


def cap_proof():
    """Proves the capped rollback without making one, for ready.py's capped rollback gate: a copy of the listener's live /state with spend.capped set
    true, and `canaryd.py observe --dry-run --listener-state <that copy>` run against it as its own process. It passes when the dry run exits 0 and,
    naming the cap, says what it would roll back (every key SUPERCI_JOBS lists) or that SUPERCI_JOBS lists nothing. Kept as state["cap_proof"]."""
    source = os.environ.get("CANARY_LISTENER_STATE") or LISTENER_STATE
    t, keys = iso(now()), []
    try:
        got = read_listener(source)
    except RuntimeError as e:
        ok, text = False, f"the listener's /state is unreadable, so there is no capped copy to run: {e}"
    else:
        f = path("cap-proof-state.json")
        with open(f, "w") as fh:
            json.dump(dict(got, spend=dict(got["spend"], capped=True)), fh)
        own(f)
        try:
            p = subprocess.run([sys.executable, "-B", os.path.abspath(__file__), "observe", "--dry-run", "--listener-state", f],
                               capture_output=True, text=True, timeout=CAP_PROOF_TIMEOUT)
            said = [x.strip() for x in (p.stdout + p.stderr).splitlines() if x.strip()]
            keys = [m.group(1) for x in said for m in [re.match(r"DRY RUN: would roll back (\S+)", x)] if m]
            ok = p.returncode == 0 and any("spend.capped" in x for x in said) and bool(keys or any("lists nothing" in x for x in said))
            last = next((x for x in said if "spend.capped" in x), said[-1] if said else "")
            text = apptoken._clean((last if ok else f"exit {p.returncode}: {said[-1] if said else 'no output'}")[:250])
        except subprocess.TimeoutExpired:
            ok, text = False, f"the dry run ran past {CAP_PROOF_TIMEOUT} s"
    with transaction() as state:
        state["cap_proof"] = {"at": t, "ok": ok, "text": text, "keys": keys, "source": source}
        note(state, outcome="cap-proof", text=("passed: " if ok else "failed: ") + text)
    return ok


def ready():
    """ready.py once, under ready.lock (a second run while one runs does nothing), in its own process group, bounded by READY_TIMEOUT. The capped rollback
    is proven first (cap_proof), so the state ready.py reads holds a fresh proof."""
    os.makedirs(path("out"), exist_ok=True)
    with open(path("ready.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("a readiness run is running", file=sys.stderr)
            return 0
        cap_proof()
        with transaction() as state:
            keys, windows = ready_args(state)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now()))
        out, js = path(f"out/ready-{stamp}.txt"), path(f"out/ready-{stamp}.json")
        if not keys:
            code, line = None, "no key to judge: CANARY_READY_KEYS is unset and the state knows no key"
        else:
            argv = [sys.executable, "-B", READY_PY, "--keys", ",".join(keys), *[x for w in windows for x in ("--window", w)], "--cache", gate_cache(),
                    "--stall-state", path("stall"), "--out", path(f"out/ready-{stamp}"), "--json", js, "--canary-state", path("state.json"),
                    "--window-hours", WINDOW_HOURS]  # the canary's window, so the jobs its ticks read into GATE_CACHE are the ones ready.py reads
            env = dict(os.environ, SUPERCI_TIMELINE_LEGACY="0")
            with open(out, "w") as fh:
                p = subprocess.Popen(argv, env=env, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    code = p.wait(timeout=READY_TIMEOUT)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
                    code = None
            with open(out) as fh:
                tail = [x.strip() for x in fh if x.strip()]
            verdict = next((x for x in reversed(tail) if x.startswith(("READY", "NOT READY"))), None)
            if code is None:
                line = f"stopped at {READY_TIMEOUT} s with no verdict ({out})"
            elif code in (0, 1) and verdict:
                line = verdict
            else:
                code, line = None, apptoken._clean(f"ready.py exited {code} with no verdict: {(tail[-1] if tail else '')[:250]} ({out})")
        try:
            with open(js) as fh:
                cost = json.load(fh).get("cost")
        except (OSError, ValueError):
            cost = None
        with transaction() as state:
            state["ready"] = {"at": iso(now()), "keys": keys, "windows": windows, "exit": code, "verdict": line, "cost": cost, "out": out, "json": js}
            note(state, outcome="ready", text=line, out=out)
            if code in (0, 1):
                metric(state, "ReadyVerdict", 1 if code == 0 else 0)
        flush()
    return 0 if code in (0, 1) else 1


def ago(text, t):
    return f"{int(t - epoch(text))} s ago" if text else "never"


def status(state, as_json=False, local=True):
    """`local` is false for the copy in S3, which cannot say whether the listener's hold-promotions file is there."""
    if state is None:
        print("no canary state")
        return 1
    if as_json:
        print(json.dumps(state, indent=1, sort_keys=True))
        return 0
    jobs, ticked = state.get("jobs") or {}, state.get("ticked") or {}
    t, e = now(), interval(state) if state.get("keys") is not None else every()
    print(f"SUPERCI_JOBS {jobs.get('value')} (updated {jobs.get('updated_at')}, observed {ago(jobs.get('at'), t)})")
    hold = hold_file_reason() if local else None
    if hold:
        print(f"promotions HELD: {hold} (remove the file to release them)")
    if state.get("observe_error"):
        print(f"  observe failing since {state['observe_error']['at']}: {state['observe_error']['why']}")
    print(f"last tick began {ago(ticked.get('at'), t)}, {'ended ' + ago(ticked['done'], t) if ticked.get('done') else 'running or died'}")
    if state.get("restored"):
        print(f"state restored from {state['restored']['from']} at {state['restored']['at']}")
    if state.get("outbox"):
        print(f"{len(state['outbox'])} metric data not yet sent")
    rd = state.get("ready")
    print(f"readiness: {rd['verdict'][:400]} ({rd['at']}, {rd['out']})" if rd else "readiness: never run (canaryd.py ready)")
    if rd and rd.get("cost"):
        print(f"  cost (report-only): {rd['cost'][:300]}")
    cp = state.get("cap_proof")
    print(f"capped rollback dry run: {'passed' if cp['ok'] else 'FAILED'} {cp['at']}: {cp['text'][:300]}" if cp else "capped rollback dry run: never run (canaryd.py ready)")
    for key, k in sorted(state["keys"].items()):
        last, check = k.get("last") or {}, k.get("last_check") or {}
        nxt = "now" if k["listed"] and not last else (iso(epoch(last["at"]) + e) if k["listed"] else "-")
        print(f"{key}: {k['entry']} {'listed' if k['listed'] else 'not listed'}, SINCE {k['since']} ({k['since_by']})" + (f", UNTIL {k['until']}" if k.get("until") and not k["listed"] else ""))
        print(f"  last: {last.get('outcome', 'none')} {last.get('at', '')} {last.get('text', '')[:300]}")
        print(f"  last verdict: {check.get('at', 'none')} {check.get('verdict', '')[:300]}")
        print(f"  next check: {nxt}; ticks with no check: {k['nocheck']}{'; a check is running since ' + k['inflight']['at'] if k.get('inflight') else ''}")
        if k.get("target"):
            ls = keymap.legs(k['target'])
            print(f"  judged as {k['target']['workflow']} job {k['target']['job']} (legs named {k['target']['name']})" if len(ls) == 1 else
                  f"  judged as job {k['target']['job']} over {len(keymap.workflows(k['target']))} workflows (legs " + "; ".join(f"{wf}: {name}" for wf, name in ls) + ")")
        for pr in k.get("promotions", []):
            print(f"  PROMOTED {pr['at']}: {pr['entry']} -> {pr['entry'].split('@')[0]} on {pr['verdict'][:200]}")
        for rb in k["rollbacks"]:
            print(f"  ROLLED BACK {rb['at']}: {rb['line'][:300]} (SUPERCI_JOBS was {rb['before']}, now {rb['after']})")
    for key, pr in sorted((state.get("promote") or {}).items()):
        print(f"promotion due: {pr['entry']} -> {key} (KEEP at {pr['at']}), written once the next tick has checked its workflow")
    print("recent:")
    for r in state["recent"][-20:]:
        print("  " + json.dumps(r, sort_keys=True)[:400])
    return 0


def probe():
    """What a check needs, asked the way canary.sh and gate.py ask it: the instance role as ci-runners (243891825325), a read of the
    superci-pull- alarms (gate.py's alarm_states), and gh. Run by superci-canary-probe.service, which has the tick's user and
    environment, so it fails when the tick would; kept in the state as `probe` for health. Exit 1 when any fails."""
    bad, seen = [], []
    p = aws("sts", "get-caller-identity", "--query", "Account", "--output", "text")
    who = p.stdout.strip()
    if p.returncode or who != ACCOUNT:
        bad.append(f"aws --profile {PROFILE} sts get-caller-identity: {who or p.stderr.strip()[:200]}, not {ACCOUNT}")
    else:
        seen.append(f"account {who}")
    p = aws("cloudwatch", "describe-alarms", "--region", REGION, "--alarm-name-prefix", "superci-pull-", "--max-items", "1")
    if p.returncode:
        bad.append(f"cloudwatch describe-alarms: {p.stderr.strip()[:200]}")
    else:
        seen.append("describe-alarms")
    try:
        g = subprocess.run(["gh", "--version"], capture_output=True, text=True, timeout=30)
        gh = g.stdout.split("\n")[0].strip() if not g.returncode else ""
        why = g.stderr.strip()[:200] or f"exit {g.returncode}"
    except (OSError, subprocess.TimeoutExpired) as e:
        gh, why = "", str(e)[:200]
    if gh:
        seen.append(gh)
    else:
        bad.append(f"gh --version: {why}")
    text = apptoken._clean("; ".join(bad) if bad else ", ".join(seen))
    with transaction() as state:
        state["probe"] = {"at": iso(now()), "ns": time.time_ns(), "ok": not bad, "text": text}
    print(("ok    " if not bad else "FAIL  ") + "probe: " + text)
    return 1 if bad else 0


def health():
    """verify-release.sh's check on the listener (as root): one line, exit 1 on a failure. It starts the probe unit and waits for it."""
    bad = []
    for unit in ("superci-canary.timer", "superci-canary-observe.timer"):
        state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
        if state != "active":
            bad.append(f"{unit} is {state or 'unknown'}")
    asked = time.time_ns()
    started = subprocess.run(["systemctl", "start", "superci-canary-probe.service"], capture_output=True, text=True)
    s, t = load(), now()
    pr = (s or {}).get("probe") or {}
    if (pr.get("ns") or 0) < asked:  # a probe record from before this ask is an older run's
        bad.append(f"the probe did not run (systemctl start superci-canary-probe.service: exit {started.returncode} {started.stderr.strip()[:200]})")
    elif not pr.get("ok"):
        bad.append(f"the probe failed: {pr['text']}")
    if s is None:
        bad.append(f"no {path('state.json')}")
    else:
        seen = (s.get("jobs") or {}).get("at")
        if not seen or t - epoch(seen) > FRESH:
            bad.append(f"observe last read SUPERCI_JOBS {ago(seen, t)}" + (f" ({s['observe_error']['why'][:200]})" if s.get("observe_error") else ""))
        began = (s.get("ticked") or {}).get("at")
        running = subprocess.run(["systemctl", "is-active", "superci-canary.service"], capture_output=True, text=True).stdout.strip() == "activating"
        if not running and (not began or t - epoch(began) > FRESH):
            bad.append(f"the last tick began {ago(began, t)} and none is running")
    if bad:
        print("FAIL  canary: " + "; ".join(bad))
        return 1
    print(f"ok    canary: timers active, SUPERCI_JOBS observed {ago(s['jobs']['at'], t)}, last tick began {ago(s['ticked']['at'], t)}, probe: {pr['text']}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("observe")
    o.add_argument("--dry-run", action="store_true", help="read the listener's /state and SUPERCI_JOBS, print the rollback it would make, write nothing")
    o.add_argument("--listener-state", metavar="URL|FILE", help=f"the /state to read (default CANARY_LISTENER_STATE, else {LISTENER_STATE}); a file is a saved copy")
    o.add_argument("--jobs-file", metavar="FILE", help="with --dry-run: a JSON array of SUPERCI_JOBS entries to use in place of reading the variable")
    sub.add_parser("tick")
    sub.add_parser("health")
    sub.add_parser("probe")
    sub.add_parser("ready")
    s = sub.add_parser("since")
    s.add_argument("key")
    s.add_argument("when", help="YYYY-MM-DDTHH:MM:SSZ")
    s.add_argument("until", nargs="?", help="YYYY-MM-DDTHH:MM:SSZ: the end of a routing that is over (its last routed window, for `ready`)")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    st.add_argument("--s3", action="store_true", help=f"read the copy in S3 ({STATE_S3 or 'CANARY_STATE_S3'}) with aws --profile {PROFILE}")
    a = p.parse_args(argv)
    if a.cmd == "observe" and a.jobs_file is not None and not a.dry_run:
        o.error("--jobs-file needs --dry-run: a real rollback reads the live SUPERCI_JOBS")
    try:
        return run(a)
    except Unready as e:
        print(f"canaryd {a.cmd}: {e}", file=sys.stderr)
        return 1


def run(a):
    if a.cmd == "observe":
        return observe(a.dry_run, a.listener_state, a.jobs_file)
    if a.cmd == "tick":
        return tick()
    if a.cmd == "health":
        return health()
    if a.cmd == "probe":
        return probe()
    if a.cmd == "ready":
        return ready()
    if a.cmd == "since":
        return since(a.key, a.when, a.until)
    if a.s3:
        # An operator's host may export keys of another account; on the listener only the tick's own role is ever used, and its probe checks that.
        import timeline  # noqa: E402 (apptoken's directory, on the path above)
        timeline.require_ci_runners(["aws", "--profile", PROFILE])
        url = STATE_S3 or "s3://superci-pull-243891825325/canary-state/state.json"
        q = aws("s3", "cp", "--only-show-errors", url, "-")
        if q.returncode:
            print(f"cannot read {url}: {q.stderr.strip()[:300]}", file=sys.stderr)
            return 1
        return status(json.loads(q.stdout), a.json, local=False)
    return status(load(), a.json)


if __name__ == "__main__":
    sys.exit(main())
