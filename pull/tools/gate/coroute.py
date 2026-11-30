#!/usr/bin/env python3
"""coroute: SUPERCI_JOBS keys that must be routed together, because the jobs they switch hand data to each other through a fleet-local store.

A job whose consumer reads an actions cache that its producer wrote in the same run (or that a sibling's lookup decided on) finds the entry only on the
fleet the producer ran on: a cache is per fleet. Each job has its own SUPERCI_JOBS key, so routing one and not the other (or one at @50 and the other
at @10) puts them on different fleets for some run ids and the consumer fails. Nov 29: `bundle-tests` ran on superci while `bake` ran on Blacksmith, missed
the bake's cache and failed (megpt #40149 has since given that miss a neutral way out, an artifact and the release store, so that pair needs no group). coroute.json holds the groups of keys that share a fleet; this module is the rule, and everything that writes or judges
SUPERCI_JOBS asks it (canaryd's observe and promote, canary.sh's rollback, route-edit.sh).

A group is routed when each of its keys is an entry in any form (`k`, `k@10`, `k@50`, `k@90`) or `*` is: all members, or none. A routed group is
routed alike: every member plain, or every member at the same percentage, so each run id lands on one fleet for all of them (@N is decided by the last
digit of the run id, the same for every key).

  coroute.py check '["verify-android-owner/plan","verify-android-owner/journey@50"]'     exit 1 with the groups it splits, 0 when none (route-edit.sh runs this on the list it is about to write)
  coroute.py groups                         the groups in force
  coroute.py rollback KEY VALUE             the keys a rollback of KEY takes out of VALUE in its one write, as JSON (canary.sh's remove: the key and every routed member of its group)
  coroute.py build RAW.json [--keep FILE] [--sha C]   coroute.json regenerated from the cross-fleet audit's raw.json (crossfleet.py): the connected sets of switched
                                            jobs that hand data through a cache keyed by a needs output (a miss there FAILS the consumer, unless the audit finds a neutral way out), joined with the
                                            `pinned` groups of FILE (default: the coroute.json in force: what the audit cannot see, such as a lookup-only
                                            job). Re-run it, with `keymap.py build`, whenever megpt-mono's workflows change.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GROUPS = os.environ.get("CANARY_COROUTE", os.path.join(HERE, "coroute.json"))
HARD_FAMILY = "key-from-needs"  # crossfleet.py's family of a cache key built from a `needs` output: a miss fails the consumer (the others rebuild)


def load(file=None):
    """The groups in force: [{"keys": [...], "why": str, "pinned": bool}], the file's. Raises ValueError (with why) when the file is unreadable or malformed,
    FileNotFoundError when there is none: the callers say so, and no group is then enforced."""
    with open(file or GROUPS) as fh:
        data = json.load(fh)
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ValueError(f"{file or GROUPS}: no `groups` list")
    out = []
    for g in groups:
        keys = g.get("keys") if isinstance(g, dict) else None
        if not isinstance(keys, list) or len(keys) < 2 or not all(isinstance(k, str) and k for k in keys):
            raise ValueError(f"{file or GROUPS}: a group needs 2 or more keys, got {g!r}")
        out.append({"keys": sorted(set(keys)), "why": str(g.get("why") or ""), "pinned": bool(g.get("pinned"))})
    return out


def forms(entries):
    """{key: its share}: "plain" for a key listed whole (`k`), else the largest percentage it is listed at (`k@50` is 50), as canaryd's entry_of reads a key. `*`
    is no key: see check()."""
    out = {}
    for e in entries or []:
        key, _, pct = e.partition("@")
        if key == "*":
            continue
        share = int(pct) if pct.isdigit() else "plain" if not pct else None
        if share is None:
            continue
        old = out.get(key)
        out[key] = "plain" if "plain" in (old, share) else max(x for x in (old, share) if x is not None)
    return out


def check(entries, groups):
    """[why] for each group the entries split: some members routed and some not, or routed at different shares. Empty when the entries split none. `*` routes
    every key whole, so it splits nothing."""
    entries = [e for e in entries or [] if isinstance(e, str)]
    if "*" in entries:
        return []
    got, out = forms(entries), []
    for g in groups:
        routed = [k for k in g["keys"] if k in got]
        name = "[" + ", ".join(g["keys"]) + "]"
        if routed and len(routed) < len(g["keys"]):
            out.append(f"group {name} is split: {', '.join(routed)} routed, {', '.join(k for k in g['keys'] if k not in got)} not; its jobs hand data through a fleet-local cache and must share a fleet" + (f" ({g['why'][:160]})" if g["why"] else ""))
        elif len(routed) == len(g["keys"]) and len({got[k] for k in routed}) > 1:
            shown = ", ".join(f"{k}{'' if got[k] == 'plain' else '@' + str(got[k])}" for k in routed)
            out.append(f"group {name} is routed at different shares: {shown}; each member must be plain, or at the same @percentage, so one run lands on one fleet" + (f" ({g['why'][:160]})" if g["why"] else ""))
    return out


def rollback_keys(key, entries, groups):
    """(keys, group): what a rollback of `key` takes out of `entries` in its one write. A rollback that took one member back would leave its group split, so it
    takes `key` and every other member of its groups that `entries` routes; `group` is those groups' members (None when `key` is in no group). `*` routes no
    key of its own: it stays, as it does for a key outside every group."""
    got = forms(entries)
    group = sorted({m for g in groups if key in g["keys"] for m in g["keys"]})
    return sorted({key} | {m for m in group if m in got}), group or None


def derive(raw):
    """The groups the audit's raw.json implies: the connected sets (by key) of switched jobs joined by a HARD_FAMILY cache pair that has no neutral way out of a miss. [{"keys", "why"}]."""
    jobs, parent = raw["jobs"], {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    why = {}
    for x in raw["cache_pairs"]:
        if x.get("fam") != HARD_FAMILY or x.get("neutral"):
            continue
        pr, cr = jobs[x["p"]]["runner"], jobs[x["c"]]["runner"]
        if pr.get("kind") != "switched" or cr.get("kind") != "switched" or pr["key"] == cr["key"]:
            continue
        parent[find(pr["key"])] = find(cr["key"])
        why.setdefault(pr["key"], f"{jobs[x['p']]['wf']}: {jobs[x['p']]['id']} hands {jobs[x['c']]['id']} data through a fleet-local cache keyed by a needs output ({x['kind']})")
    sets = {}
    for k in list(parent):
        sets.setdefault(find(k), set()).add(k)
    return [{"keys": sorted(s), "why": next((why[k] for k in sorted(s) if k in why), "")} for s in sets.values() if len(s) > 1]


def merge(derived, existing):
    """The groups of `derived` plus the `pinned` groups of `existing`, a pinned group joined with every derived group it shares a key with (sets that share a
    key are one group). A group of `existing` that is not pinned and not derived is dropped: the audit no longer finds its handoff."""
    pool = [{"keys": set(g["keys"]), "why": g["why"], "pinned": False} for g in derived]
    pool += [{"keys": set(g["keys"]), "why": g["why"], "pinned": True} for g in existing if g.get("pinned")]
    merged = []
    for g in pool:
        for m in [m for m in merged if m["keys"] & g["keys"]]:
            g = {"keys": g["keys"] | m["keys"], "why": m["why"] if m["pinned"] or not g["why"] else g["why"], "pinned": g["pinned"] or m["pinned"]}
            merged.remove(m)
        merged.append(g)
    out = [{"keys": sorted(g["keys"]), "why": g["why"], **({"pinned": True} if g["pinned"] else {})} for g in merged]
    return sorted(out, key=lambda g: g["keys"])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("value", help="a SUPERCI_JOBS value: a JSON array of entries")
    c.add_argument("--groups", default=None)
    g = sub.add_parser("groups")
    g.add_argument("--groups", default=None)
    b = sub.add_parser("build")
    b.add_argument("raw", help="the audit's raw.json")
    b.add_argument("--keep", default=None, help="the coroute.json whose pinned groups are kept (default: the one in force)")
    b.add_argument("--sha", default=None, help="the megpt-mono commit the audit read (its run.stamp), kept in the file")
    r = sub.add_parser("rollback")
    r.add_argument("key")
    r.add_argument("value", help="SUPERCI_JOBS as the rollback read it: a JSON array of entries")
    r.add_argument("--groups", default=None)
    a = p.parse_args(argv)
    if a.cmd == "build":
        with open(a.raw) as fh:
            raw = json.load(fh)
        try:
            existing = load(a.keep)
        except FileNotFoundError:
            existing = []
        out = merge(derive(raw), existing)
        old = {tuple(g["keys"]) for g in existing}
        for g in out:
            if tuple(g["keys"]) not in old:
                print(f"new group {g['keys']}", file=sys.stderr)
        for g in existing:
            if tuple(g["keys"]) not in {tuple(x["keys"]) for x in out}:
                print(f"dropped group {g['keys']}: no longer derived and not pinned", file=sys.stderr)
        print(json.dumps({"groups": out, **({"megpt": a.sha} if a.sha else {})}, indent=1))
        return 0
    try:
        groups = load(a.groups)
    except (OSError, ValueError) as e:
        if a.cmd == "rollback":  # a bad group file never holds a rollback back: the key goes alone, and the caller says why
            print(json.dumps({"keys": [a.key], "group": None, "unreadable": f"cannot read the co-routing groups: {e}"[:300]}))
            return 0
        print(f"refusing: cannot read the co-routing groups: {e}", file=sys.stderr)
        return 2
    if a.cmd == "groups":
        for grp in groups:
            print(f"{', '.join(grp['keys'])}: {grp['why']}")
        return 0
    try:
        entries = json.loads(a.value)
        if not isinstance(entries, list):
            raise ValueError("not an array")
    except ValueError as e:
        print(f"refusing: {a.value[:100]} is not a JSON array of entries ({e})", file=sys.stderr)
        return 2
    if a.cmd == "rollback":
        keys, group = rollback_keys(a.key, entries, groups)
        print(json.dumps({"keys": keys, "group": group, "unreadable": None}))
        return 0
    bad = check(entries, groups)
    for line in bad:
        print(f"refusing: {line}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
