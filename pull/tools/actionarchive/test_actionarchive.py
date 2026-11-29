import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "actionarchive.py")
REPO = os.path.join(HERE, "testdata", "repo")
REMOTE = os.path.join(HERE, "testdata", "remote")
EXPECTED = os.path.join(HERE, "testdata", "expected.list")


def run(*args, env=None):
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run([sys.executable, "-I", TOOL, *args], capture_output=True, text=True, env=e)


def slurp(path):
    with open(path) as f:
        return f.read()


def pins(out):
    return [l for l in out.splitlines() if l and not l.startswith("#")]


class Generator(unittest.TestCase):
    def want(self):
        return pins(slurp(EXPECTED))

    def test_finds_every_remote_pin_through_local_and_remote_composites(self):
        # ci.yml and deploy.yml name actions directly; .github/actions/setup is a local composite that names another local
        # composite (inner, a .yaml file); acid/.github/actions/apt is a local composite outside the root .github; and
        # owner/composite-action/sub/dir is a remote composite action whose own `uses:` is a pin of its own.
        p = run("gen", "--dir", REPO, "--remote", REMOTE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pins(p.stdout), self.want())

    def test_a_path_action_is_its_repositorys_archive_and_a_pin_is_listed_once(self):
        got = pins(run("gen", "--dir", REPO, "--remote", REMOTE).stdout)
        self.assertEqual(sum(1 for l in got if l.startswith("actions/cache@")), 1)  # cache/restore and "cache/save" quoted
        self.assertEqual(sum(1 for l in got if l.startswith("actions/checkout@")), 1)  # in two workflows
        self.assertFalse([l for l in got if "/" in l.split("@")[0].split("/", 1)[1]], "a path leaked into a name: %s" % got)

    def test_skips_what_needs_no_archive(self):
        # local, docker://, a comment, a run: line, and a reusable workflow (the server expands it): none is a pin.
        got = "\n".join(pins(run("gen", "--dir", REPO, "--remote", REMOTE).stdout))
        for absent in ("alpine", "commented/out", "not/a-step", "other/workflows"):
            self.assertNotIn(absent, got)

    def test_a_tag_is_reported_not_listed(self):
        p = run("gen", "--dir", REPO, "--remote", REMOTE)
        self.assertNotIn("setup-node", p.stdout)
        self.assertIn("not baked (no sha to name its archive by): actions/setup-node@v4", p.stderr)

    def test_without_following_remote_composites_the_nested_pin_is_not_found(self):
        got = pins(run("gen", "--dir", REPO, "--remote", "none").stdout)
        self.assertEqual(got, [l for l in self.want() if not l.startswith("nested/dep@")])

    def test_a_git_ref_reads_the_same_pins_as_a_directory(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["cp", "-a", REPO + "/.", d], check=True)
            for cmd in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"]):
                subprocess.run(["git", "-C", d, *cmd], check=True, capture_output=True)
            p = run("gen", "--git", d, "HEAD", "--remote", REMOTE)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(pins(p.stdout), self.want())

    def test_gh_reads_the_same_pins_through_one_graphql_call(self):
        # a gh on PATH that answers the query from the fixture, in the shape GitHub's GraphQL answers a tree of blobs
        with tempfile.TemporaryDirectory() as d:
            gh = os.path.join(d, "gh")
            with open(gh, "w") as f:
                f.write('#!/usr/bin/env python3\nimport json, os, sys\nroot = %r\n' % REPO + '''
def tree(path):
    out = []
    for n in sorted(os.listdir(path)):
        p = os.path.join(path, n)
        if os.path.isdir(p):
            out.append({"name": n, "type": "tree", "object": {"entries": tree(p)}})
        else:
            out.append({"name": n, "type": "blob", "object": {"text": open(p).read(), "isTruncated": False}})
    return out
q = [a for a in sys.argv if a.startswith("query=")][0]
if ":.github" in q:
    obj = {"entries": tree(os.path.join(root, ".github"))}
else:
    path = q.split('expression: "')[1].split('"')[0].split(":", 1)[1]
    p = os.path.join(root, path)
    obj = {"text": open(p).read()} if os.path.isfile(p) else None
print(json.dumps({"data": {"repository": {"object": obj}}}))
''')
            os.chmod(gh, 0o755)
            p = run("gen", "--gh", "o/r", "main", "--remote", REMOTE, env={"PATH": d + os.pathsep + os.environ["PATH"]})
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(pins(p.stdout), self.want())

    def test_a_repository_that_cannot_be_read_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            p = run("check", "--git", d, "HEAD", EXPECTED)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("cannot read the repository", p.stderr)

    def test_gen_writes_a_list_check_reads_back(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "archive.list")
            self.assertEqual(run("gen", "--dir", REPO, "--remote", REMOTE, "--out", out).returncode, 0)
            self.assertEqual(pins(slurp(out)), self.want())
            p = run("check", "--dir", REPO, "--remote", REMOTE, out)
            self.assertEqual(p.returncode, 0, p.stdout)


class Drift(unittest.TestCase):
    def listing(self, d, lines):
        p = os.path.join(d, "archive.list")
        with open(p, "w") as f:
            f.write("# a list\n" + "".join(l + "\n" for l in lines))
        return p

    def test_check_names_a_pin_the_list_lacks_and_exits_1(self):
        want = pins(slurp(EXPECTED))
        with tempfile.TemporaryDirectory() as d:
            lacking = want[2]
            p = run("check", "--dir", REPO, "--remote", REMOTE, self.listing(d, [l for l in want if l != lacking]))
            self.assertEqual(p.returncode, 1, p.stdout)
            self.assertIn("missing %s" % lacking, p.stdout)
            self.assertEqual(sum(1 for l in p.stdout.splitlines() if l.startswith("missing ")), 1)

    def test_a_pin_that_moved_is_missing_and_the_old_one_is_stale_but_only_missing_fails(self):
        want = pins(slurp(EXPECTED))
        old = "actions/checkout@" + "a" * 40
        with tempfile.TemporaryDirectory() as d:
            lst = self.listing(d, [l for l in want if not l.startswith("actions/checkout@")] + [old])
            p = run("check", "--dir", REPO, "--remote", REMOTE, lst)
            self.assertEqual(p.returncode, 1)
            self.assertIn("missing actions/checkout@" + "1" * 40, p.stdout)
            self.assertIn("stale   " + old, p.stdout)
            p = run("check", "--dir", REPO, "--remote", REMOTE, self.listing(d, want + [old]))
            self.assertEqual(p.returncode, 0, p.stdout)  # a stale line costs nothing
            self.assertIn("stale   " + old, p.stdout)

    def test_a_list_line_that_is_not_a_pin_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p = run("check", "--dir", REPO, "--remote", REMOTE, self.listing(d, ["actions/checkout@v4"]))
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("not owner/repo@<40 hex>", p.stderr)


class CheckedInList(unittest.TestCase):
    def test_the_checked_in_list_is_well_formed_sorted_and_unique(self):
        path = os.path.join(HERE, "..", "..", "actions", "archive.list")
        got = pins(slurp(path))
        self.assertGreater(len(got), 0)
        self.assertEqual(got, sorted(set(got)))
        for l in got:
            name, sha = l.split("@")
            self.assertRegex(name, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
            self.assertRegex(sha, r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
