"""coroute.py: the rule that keys handing data through a fleet-local cache are routed together, as route-edit.sh asks it (`coroute.py check`) and as
`coroute.py build` regenerates coroute.json from the cross-fleet audit. Run through its command line, as its callers use it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "coroute.py")


def run(*args):
    return subprocess.run([sys.executable, "-B", SCRIPT, *args], capture_output=True, text=True, timeout=60)


def check(entries):
    return run("check", json.dumps(entries))


class Check(unittest.TestCase):
    PLAN, JOURNEY = "verify-android-owner/plan", "verify-android-owner/journey"

    def test_a_member_routed_without_the_other_is_refused_and_the_group_is_named(self):
        for entries in ([self.JOURNEY + "@50"], ["test-go", self.PLAN]):
            p = check(entries)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn("refusing: group [verify-android-owner/journey, verify-android-owner/plan] is split", p.stderr)
        self.assertIn("verify-android-owner/journey routed, verify-android-owner/plan not", check([self.JOURNEY + "@50"]).stderr)

    def test_both_members_in_the_same_form_pass_whatever_the_form(self):
        for form in ("", "@10", "@50", "@90"):
            p = check([self.PLAN + form, self.JOURNEY + form, "test-go@10"])
            self.assertEqual((p.returncode, p.stderr), (0, ""), form)

    def test_members_at_different_shares_or_one_plain_among_50s_are_refused(self):
        for entries in ([self.PLAN + "@50", self.JOURNEY + "@10"], [self.PLAN, self.JOURNEY + "@50"], [self.PLAN + "@90", self.JOURNEY + "@50"]):
            p = check(entries)
            self.assertEqual(p.returncode, 1, entries)
            self.assertIn("different shares", p.stderr)

    def test_a_star_routes_every_group_whole_and_a_list_with_none_of_them_passes(self):
        self.assertEqual(check(["*"]).returncode, 0)
        self.assertEqual(check(["test-go@50", "unit-tests"]).returncode, 0)
        self.assertEqual(check([]).returncode, 0)

    def test_plain_world_bakes_keys_are_in_no_group_since_their_miss_has_a_neutral_way_out(self):
        for entries in (["bundle-tests@50"], ["key@50", "bundle-tests"], ["bake"]):
            p = check(entries)
            self.assertEqual((p.returncode, p.stderr), (0, ""), entries)

    def test_a_value_that_is_not_an_array_and_a_missing_group_file_are_refused_not_passed(self):
        self.assertEqual(run("check", "not json").returncode, 2)
        self.assertEqual(run("check", '{"a": 1}').returncode, 2)
        p = subprocess.run([sys.executable, "-B", SCRIPT, "check", "[]", "--groups", "/nonexistent/coroute.json"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn("cannot read the co-routing groups", p.stderr)

    def test_the_groups_in_force_are_the_audits_failing_pairs(self):
        lines = run("groups").stdout.splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("verify-android-owner/journey, verify-android-owner/plan:"), lines)


class Rollback(unittest.TestCase):
    """`coroute.py rollback KEY VALUE`, as canary.sh's remove asks it for the keys its one write takes out."""

    def rollback(self, key, entries, *extra):
        p = run("rollback", key, json.dumps(entries), *extra)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_a_member_takes_every_routed_member_and_a_key_outside_every_group_goes_alone(self):
        entries = ["test-go", Check.PLAN + "@50", Check.JOURNEY + "@50"]
        self.assertEqual(self.rollback(Check.JOURNEY, entries)["keys"], [Check.JOURNEY, Check.PLAN])
        self.assertEqual(self.rollback(Check.JOURNEY, entries)["group"], [Check.JOURNEY, Check.PLAN])
        self.assertEqual(self.rollback(Check.JOURNEY, [Check.JOURNEY, "test-go"])["keys"], [Check.JOURNEY], "a partner not routed is not taken")
        self.assertEqual(self.rollback("test-go", entries), {"keys": ["test-go"], "group": None, "unreadable": None})

    def test_a_group_file_that_cannot_be_read_takes_the_key_alone_and_says_why(self):
        got = self.rollback(Check.JOURNEY, [Check.PLAN, Check.JOURNEY], "--groups", "/nonexistent/coroute.json")
        self.assertEqual((got["keys"], got["group"]), ([Check.JOURNEY], None))
        self.assertIn("cannot read the co-routing groups", got["unreadable"])


class Build(unittest.TestCase):
    def raw(self, *pairs):
        jobs = {}
        for p, c in pairs:
            for u in (p, c):
                wf, _, jid = u.partition(":")
                jobs[u] = {"wf": wf, "id": jid, "runner": {"kind": "switched", "key": jid}}
        jobs["w.yml:fixed"] = {"wf": "w.yml", "id": "fixed", "runner": {"kind": "fixed-blacksmith"}}
        for u in ("w.yml:a", "w.yml:z"):
            jobs.setdefault(u, {"wf": "w.yml", "id": u.partition(":")[2], "runner": {"kind": "switched", "key": u.partition(":")[2]}})
        return {"jobs": jobs, "cache_pairs": [{"p": p, "c": c, "kind": "save->restore", "fam": "key-from-needs"} for p, c in pairs]
                + [{"p": "w.yml:a", "c": "w.yml:fixed", "kind": "save->restore", "fam": "key-from-needs"}, {"p": "w.yml:a", "c": "w.yml:z", "kind": "save->restore", "fam": "bun-modules"}]}

    def build(self, raw, keep=None):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: [os.remove(os.path.join(d, f)) for f in os.listdir(d)] + [os.rmdir(d)])
        f = os.path.join(d, "raw.json")
        with open(f, "w") as fh:
            json.dump(raw, fh)
        args = ["build", f, "--sha", "abc123"]
        if keep is not None:
            k = os.path.join(d, "keep.json")
            with open(k, "w") as fh:
                json.dump(keep, fh)
            args += ["--keep", k]
        p = run(*args)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout), p.stderr

    def test_the_hard_pairs_of_the_audit_become_groups_and_the_self_healing_ones_do_not(self):
        out, _ = self.build(self.raw(("w.yml:a", "w.yml:b"), ("w.yml:b", "w.yml:c"), ("v.yml:p", "v.yml:q")), keep={"groups": []})
        self.assertEqual([g["keys"] for g in out["groups"]], [["a", "b", "c"], ["p", "q"]])
        self.assertEqual(out["megpt"], "abc123")

    def test_a_pinned_group_is_kept_and_joined_with_the_derived_group_it_overlaps(self):
        keep = {"groups": [{"keys": ["b", "x"], "pinned": True, "why": "a lookup-only job the audit cannot see"}, {"keys": ["old", "gone"], "why": "stale"}]}
        out, err = self.build(self.raw(("w.yml:a", "w.yml:b")), keep=keep)
        self.assertEqual([g["keys"] for g in out["groups"]], [["a", "b", "x"]])
        self.assertTrue(out["groups"][0]["pinned"])
        self.assertIn("dropped group ['gone', 'old']", err)

    def test_a_pair_the_audit_found_a_neutral_way_out_of_is_no_group(self):
        raw = self.raw(("w.yml:a", "w.yml:b"), ("v.yml:p", "v.yml:q"))
        for x in raw["cache_pairs"]:
            if x["p"] == "w.yml:a" and x["c"] == "w.yml:b":
                x["neutral"] = {"artifact": "plain-world-bundle", "store": "release-store has/get (bundle-store.sh)"}
        out, _ = self.build(raw, keep={"groups": []})
        self.assertEqual([g["keys"] for g in out["groups"]], [["p", "q"]])

    def test_the_seed_in_force_survives_a_rebuild_from_an_audit_that_finds_its_pair(self):
        raw = self.raw(("plain-world-bake.yml:bake", "plain-world-bake.yml:bundle-tests"), ("verify-android-owner.yml:verify-android-owner/plan", "verify-android-owner.yml:verify-android-owner/journey"))
        for x in raw["cache_pairs"]:
            if x["p"] == "plain-world-bake.yml:bake":
                x["neutral"] = {"artifact": "plain-world-bundle", "store": "release-store has/get (bundle-store.sh)"}
        self.assertTrue(os.path.exists(os.path.join(HERE, "coroute.json")), "the seed is shipped beside keys.json")
        with open(os.path.join(HERE, "coroute.json")) as fh:
            seed = json.load(fh)
        out, _ = self.build(raw, keep=seed)
        self.assertEqual([g["keys"] for g in out["groups"]], [["verify-android-owner/journey", "verify-android-owner/plan"]])


if __name__ == "__main__":
    unittest.main()
