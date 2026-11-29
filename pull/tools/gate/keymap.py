#!/usr/bin/env python3
"""keymap: which workflow and job each SUPERCI_JOBS key moves, so the canary judges a key against its own runs.

megpt-mono's fleet switch (aura-hono-api/scripts/ci/fleet-switch.ts) writes each switched job's `runs-on:` as an expression that names
its key: `contains(vars.SUPERCI_JOBS, '"<key>"')`. A key is the job id when no other workflow has a job of that id, else
`<workflow stem>/<job id>`. A key's runs are the runs of the workflow its job is in, and its legs are the jobs of those runs whose
GitHub name is the job's: its `name:` (an expression in it matches anything, so `page ${{ matrix.page }}` is `page *`), else its id,
with GitHub's ` (<matrix values>)` after either when the name names no matrix value.

A job of a reusable workflow (one GitHub starts only through `workflow_call`) runs inside its caller's run, named
`<caller's name> / <its name>`, so its key resolves to the workflow that calls it. A reusable workflow with several callers, or one that
also has triggers of its own, has its legs in several workflows' runs: its key resolves to all of them, a `legs` list of
{workflow, name}: `<caller job's name> / <its name>` in each caller's run (a workflow with two caller jobs has two), the bare name in the
workflow's own run; `bare` is that bare name, which a listener record of the job may carry in a caller's run. The target's `workflow` and `name` are the first of them. A key no switched `runs-on:` names, one in two workflows, or
one whose callers are themselves reusable (their runs hold no legs) is unresolved, with why: the canary does not judge or promote it
and says so.

  keymap.py build <megpt-mono>/.github/workflows --sha <commit> > pull/tools/gate/keys.json   # after megpt-mono adds or renames a switched job
  keymap.py show KEY                                                                         # what the canary reads for KEY
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS = os.environ.get("CANARY_KEYS", os.path.join(HERE, "keys.json"))

_KEY = re.compile(r"""contains\(vars\.SUPERCI_JOBS, '"([^"@']+)(?:@\d+)?"'\)""")
_JOB = re.compile(r"^ {2}([\w-]+):\s*(#.*)?$")
_FIELD = re.compile(r"^ {4}([\w-]+):\s*(.*?)\s*$")
_ON = re.compile(r"^on:\s*(.*?)\s*$")
_TRIGGER = re.compile(r"^ {2}([\w-]+):")
_EXPR = re.compile(r"\$\{\{.*?\}\}")
_SIZE = re.compile(r"'superci-(\d+)cpu'")
_CALLEE = re.compile(r"^\./\.github/workflows/([\w.-]+\.ya?ml)(@.*)?$")


def _scalar(text):
    text = re.sub(r"\s+#.*$", "", text).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    return text


def _pattern(name):
    """A job name as GitHub shows it, with each expression matching anything: `page ${{ matrix.page }}` is `page *`."""
    return _EXPR.sub("*", name)


def name_matches(name, pattern):
    """Whether a GitHub job name is a leg of the job whose name pattern is `pattern` (keymap's `name`): the pattern itself, `*` matching
    anything, or the pattern then GitHub's ` (<matrix values>)`."""
    rx = "".join(".*" if part == "*" else re.escape(part) for part in re.split(r"(\*)", pattern))
    return re.fullmatch(rx, name) is not None or re.fullmatch(rx + r" \(.*\)", name) is not None


def _clash(pattern, jid, jobs):
    """The other job of the same workflow whose name a leg of `pattern` could be mistaken for, or None."""
    for other, o in sorted(jobs.items()):
        if other != jid and not o["uses"] and name_matches(_EXPR.sub("x", o["name"] or other), pattern):
            return other
    return None


def parse(text):
    """(triggers, {job id: {"name", "uses", "keys", "sizes"}}) of one workflow, read line by line as fleet-switch.ts reads it: the top-level
    `on:`, the jobs at two spaces under `jobs:`, a job's `name:` and `uses:` at four, and the keys of its switched `runs-on:`."""
    triggers, jobs = set(), {}
    section, job = None, None
    for line in text.split("\n"):
        if re.match(r"^\S", line):
            section, job = None, None
            if line.startswith("jobs:"):
                section = "jobs"
            m = _ON.match(line) or (re.match(r"^\"?on\"?:\s*(.*?)\s*$", line) if line.startswith(("on", '"on"')) else None)
            if m:
                section = "on"
                inline = _scalar(m.group(1))
                if inline:
                    triggers |= {t.strip() for t in inline.strip("[]").split(",") if t.strip()}
            continue
        if section == "on":
            m = _TRIGGER.match(line)
            if m:
                triggers.add(m.group(1))
        elif section == "jobs":
            m = _JOB.match(line)
            if m:
                job = m.group(1)
                jobs[job] = {"name": None, "uses": None, "keys": [], "sizes": []}
                continue
            if job is None:
                continue
            f = _FIELD.match(line)
            if f and f.group(1) == "name" and jobs[job]["name"] is None:
                jobs[job]["name"] = _scalar(f.group(2))
            elif f and f.group(1) == "uses":
                jobs[job]["uses"] = _scalar(f.group(2))
            if "runs-on:" in line and "vars.SUPERCI_JOBS" in line:
                for key in _KEY.findall(line):
                    if key != "*" and key not in jobs[job]["keys"]:
                        jobs[job]["keys"].append(key)
                jobs[job]["sizes"] = sorted({int(s) for s in _SIZE.findall(line)} | set(jobs[job]["sizes"]))
    return triggers, jobs


def build(workflows):
    """{key: {"workflow", "job", "name", "sizes"} or {"unresolved": why}} from {file name: text} of megpt-mono's workflows."""
    parsed = {f: parse(t) for f, t in sorted(workflows.items())}
    callers = {}
    for f, (_, jobs) in parsed.items():
        for jid, j in jobs.items():
            m = _CALLEE.match(j["uses"] or "")
            if m:
                callers.setdefault(m.group(1), []).append((f, jid, j["name"] or jid))
    sites = {}
    for f, (triggers, jobs) in parsed.items():
        for jid, j in jobs.items():
            for key in j["keys"]:
                sites.setdefault(key, []).append((f, triggers, jid, j))
    out = {}
    for key, at in sorted(sites.items()):
        if len({f for f, *_ in at}) > 1:
            out[key] = {"unresolved": f"named by jobs of {len({f for f, *_ in at})} workflows ({', '.join(sorted({f for f, *_ in at}))}): one key is one job"}
            continue
        if len(at) > 1:
            out[key] = {"unresolved": f"named by {len(at)} jobs of {at[0][0]} ({', '.join(sorted(jid for _, _, jid, _ in at))}): one key is one job"}
            continue
        f, triggers, jid, j = at[0]
        name = _pattern(j["name"] or jid)
        if not name.replace("*", "").strip():
            out[key] = {"unresolved": f"{f}:{jid} is named by an expression alone ({j['name']}): its legs cannot be told from the workflow's other jobs"}
            continue
        other = _clash(name, jid, parsed[f][1])
        if other is not None:
            out[key] = {"unresolved": f"{f}:{jid}'s name `{name}` also matches job {other}: its legs cannot be told apart"}
            continue
        entry = {"workflow": f, "job": jid, "name": name, "sizes": j["sizes"]}
        calls = sorted(callers.get(f, []))
        own = triggers - {"workflow_call"}
        if "workflow_call" in triggers and calls:
            nested = sorted({cf for cf, _, _ in calls if parsed[cf][0] and parsed[cf][0] <= {"workflow_call"}})
            if nested:  # a caller that only another workflow starts has no runs of its own: the legs are in a run nested two deep
                out[key] = {"unresolved": f"{f} is called by {', '.join(nested)}, which runs only when another workflow calls it: its legs are in a run nested two deep"}
                continue
            if not own and len(calls) == 1:
                cf, cj, cname = calls[0]
                entry = {"workflow": cf, "job": jid, "name": f"{_pattern(cname)} / {name}", "sizes": j["sizes"], "via": f"{f}, called by {cf}:{cj}"}
            else:
                # several callers, or callers and runs of its own: the legs are in the runs of each caller (one name for each caller job), and of the
                # workflow itself when it has triggers of its own
                lg = ([{"workflow": f, "name": name}] if own else []) + [{"workflow": cf, "name": f"{_pattern(cname)} / {name}"} for cf, _, cname in calls]
                entry = {"workflow": lg[0]["workflow"], "job": jid, "name": lg[0]["name"], "sizes": j["sizes"], "legs": lg,
                         "bare": name, "via": f + (f", on its own ({', '.join(sorted(own))}) and" if own else "") + f" called by {', '.join(cf + ':' + cj for cf, cj, _ in calls)}"}
        elif triggers and triggers <= {"workflow_call"}:
            out[key] = {"unresolved": f"{f} runs only when another workflow calls it, and none does"}
            continue
        out[key] = entry
    return out


def load(file=None):
    """keys.json: {"megpt": commit, "keys": {...}}; an empty map when there is none (every key is then unresolved, and says so)."""
    try:
        with open(file or KEYS) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"megpt": None, "keys": {}}


def resolve(key, keymap=None):
    """(target, None) for a key the map resolves, else (None, why). A target is {"workflow", "job", "name", "sizes"} and, when the
    job's legs are in several workflows' runs, "legs": [{"workflow", "name"}, ...] (legs() and workflows() read either shape)."""
    keymap = load() if keymap is None else keymap
    key = key.split("@")[0]
    got = keymap.get("keys", {}).get(key)
    at = f"keys.json (megpt-mono {str(keymap.get('megpt') or 'unknown')[:10]})"
    if got is None:
        return None, f"{key} is not in {at}: no switched runs-on names it there; rebuild it with keymap.py build"
    if "unresolved" in got:
        return None, f"{key}: {got['unresolved']} ({at})"
    return got, None


def legs(target):
    """[(workflow, leg name pattern)] of a resolved target: its `legs` when its job's legs are in several workflows' runs, else its one workflow and name."""
    return [(l["workflow"], l["name"]) for l in target["legs"]] if target.get("legs") else [(target["workflow"], target["name"])]


def gate_args(target):
    """gate.py job's arguments that name a target's legs: --workflow and --job-name of its first, and an --also-leg WORKFLOW=PATTERN for each other."""
    ls = legs(target)
    return (["--workflow", ls[0][0], "--job-name", ls[0][1]] + [x for wf, name in ls[1:] for x in ("--also-leg", f"{wf}={name}")]
            + (["--bare-name", target["bare"]] if len(ls) > 1 and target.get("bare") else []))


def workflows(target):
    """The distinct workflows of a resolved target's legs, in order: the runs to list for it."""
    return list(dict.fromkeys(wf for wf, _ in legs(target)))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("dir", help="megpt-mono's .github/workflows")
    b.add_argument("--sha", required=True, help="the megpt-mono commit the files are of")
    s = sub.add_parser("show")
    s.add_argument("key")
    a = p.parse_args(argv)
    if a.cmd == "build":
        files = {f: open(os.path.join(a.dir, f)).read() for f in os.listdir(a.dir) if f.endswith((".yml", ".yaml"))}
        print(json.dumps({"megpt": a.sha, "keys": build(files)}, indent=1, sort_keys=True))
        return 0
    target, why = resolve(a.key)
    print(json.dumps(target) if target else why)
    return 0 if target else 1


if __name__ == "__main__":
    sys.exit(main())
