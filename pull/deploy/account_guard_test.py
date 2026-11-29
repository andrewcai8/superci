#!/usr/bin/env python3
"""Every script that calls AWS from a workstation acts only in ci-runners (243891825325), through one check.

A host may export keys of another account (this repository's operators' workstations hold production keys, and exported keys beat
AWS_PROFILE), so `aws sts get-caller-identity` answers the account before a script's first other AWS call, and a script that gets
another account stops. The check is `require_ci_runners`: deploy/account-lib.sh for the shell, tools/timeline/timeline.py for Python.

  1. each function, against a fake aws whose sts answers production's account: it exits non-zero, prints the account and no key, and no
     other aws call follows;
  2. the enumeration: every shell and Python file that calls AWS is an operator entry point that calls the function before its first
     other AWS call (ENTRIES), or a row of EXEMPT with its reason. A new script that calls AWS and is in neither fails here;
  3. each entry point run under that fake: it exits non-zero and the fake's log holds the sts call only.

Run: python3 -I pull/deploy/account_guard_test.py   (pull/account_guard_test.go runs it under `go test`)
"""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))  # pull/deploy
PULL = os.path.dirname(HERE)
LIB = os.path.join(HERE, "account-lib.sh")
FAKE_AWS = os.path.join(HERE, "testdata", "aws")  # logs every call to $FAKE_AWS/calls.log; its sts answers $FAKE_AWS/account, else ci-runners
sys.path.insert(0, os.path.join(PULL, "tools", "timeline"))
import timeline as T  # noqa: E402

CI_RUNNERS = "243891825325"
PRODUCTION = "060795898020"
KEY = "AKIATESTKEYNOTREAL"
SECRET = "secret-not-real-0123456789"
STS = "sts get-caller-identity --query Account --output text"

# Where the scan looks (everything under these, but testdata and fixtures) and which files it takes for a script of ours.
SCAN_ROOTS = ("deploy", "cache", "tools", "bench", "parity")
SCAN_TOP = ("boot.sh", "hydrate-stop.sh")
SKIP_DIRS = {"testdata", "fixtures", "node_modules", "__pycache__", ".git"}
SH_AWS = re.compile(r"""(?<![\w./@-])aws(?=[\s"'])|\$A\b|\$\{A\}|\breleased_object\b|\bic_retry\b""")
# timeline.insights runs Logs Insights through timeline.aws, so a tool that calls it calls AWS (stallrep.py reads only that way).
PY_AWS = re.compile(r"""["']aws["']|\bboto3\b|\b(?:T|timeline)\.(?:aws|insights)\(""")

# Operator entry points: path -> (how its guard is placed, the arguments that run it, which a foreign account must stop at sts).
#   shell     sources deploy/account-lib.sh and calls require_ci_runners before any other AWS call
#   shell-py  a shell script that ships to the listener beside timeline.py, so it calls timeline.require_ci_runners
#   py        calls timeline.require_ci_runners before its first other AWS call
#   delegates reaches AWS only through timeline.aws (whose first call runs the check) and deploy/ssh.sh (which has the guard)
#   canaryd   the operator's `status --s3` path of the listener's canary
TMP = "@TMP@"  # a temporary directory, made for each run
ENTRIES = {
    "deploy/alarms.sh": ("shell", []),
    "deploy/build.sh": ("shell", [TMP + "/out"]),
    "deploy/canary-iam.sh": ("shell", ["--dry-run"]),
    "deploy/dev.sh": ("shell", ["up", "lab1"]),
    "deploy/ecr-mirror.sh": ("shell", ["--apply"]),
    "deploy/ecr-sync.sh": ("shell", ["--apply"]),
    "deploy/down.sh": ("shell", ["true"]),
    "deploy/identity.sh": ("shell", ["status"]),
    "deploy/image.sh": ("shell", []),
    "deploy/parity.sh": ("shell", ["0123456789abcdef0123456789abcdef01234567"]),
    "deploy/release.sh": ("shell", [TMP + "/rel", "true"]),
    "deploy/ssh.sh": ("shell", ["true"]),
    "deploy/templates.sh": ("shell", ["check"]),
    "deploy/test.sh": ("shell", []),
    "deploy/timeline.sh": ("shell", []),
    "deploy/up.sh": ("shell", ["203.0.113.7/32"]),
    "deploy/verify-release.sh": ("shell", []),
    "cache/deploy/up.sh": ("shell", []),
    "cache/deploy/down.sh": ("shell", []),
    "cache/deploy/release.sh": ("shell", [TMP + "/rel"]),
    "tools/disk/lab.sh": ("shell", []),
    "tools/gate/canary.sh": ("shell-py", ["2026-11-28T00:00:00Z", "2026-11-29T00:00:00Z", "verify-tools"]),
    "tools/timeline/timeline.py": ("py", ["job", "1"]),
    "tools/cost/cost.py": ("py", []),
    "bench/measure.py": ("py", ["ci/load", "2026-11-28T00:00:00Z", "2026-11-28T01:00:00Z"]),
    "bench/orphans.py": ("py", []),
    # ready.py also runs on the listener, from canaryd's `ready` timer, under its instance role: its check passes there (the role is ci-runners')
    # as canary.sh's does on every tick, and that run is not a boot, health or config path, so a refused or unanswered sts only ends it with no verdict.
    "tools/gate/ready.py": ("py", ["--keys", "test-go", "--since", "2026-11-28T00:00:00Z", "--cache", TMP + "/cache", "--canary-state", TMP + "/state.json"]),
    "tools/gate/stallrep.py": ("py", ["--since", "2026-11-28T00:00:00Z", "--cache", TMP + "/cache", "--state", TMP + "/stall"]),
    "tools/cost/costline.py": ("py", ["--skip-split"]),
    "tools/gate/gate.py": ("delegates", ["job", "unit-tests", "--branch-glob", "main"]),
    "tools/logs/logs.py": ("delegates", ["https://github.com/Authentic-Intelligence/megpt-mono/actions/runs/1/job/2"]),
    "tools/gate/typetrial.py": ("delegates", ["--switch", "2026-11-28T19:05:00Z", "--type", "m8a.2xlarge", "--skip-gate"]),
    # canaryd's timers (observe, tick, probe, ready) run on the listener under its role and carry no check of their own (#128's rule for machine-side
    # code); `ready` reaches AWS only through ready.py, whose own check is above.
    "tools/gate/canaryd.py": ("canaryd", ["status", "--s3"]),
}
# More runs of the delegating tools: a command that reaches AWS by its own route is still stopped at sts.
EXTRA_RUNS = {
    "tools/gate/gate.py": [["scale", "--from", "2026-11-28T00:00:00Z", "--to", "2026-11-28T01:00:00Z", "--trace", TMP + "/trace.json"],
                           ["replay-trace", "--hour", "2026-11-28T00:00:00Z", "--out", TMP + "/out.json"]],
    "tools/timeline/timeline.py": [["export", "--day", "2026-11-27"]],
}
# Files that call AWS and are not operator entry points, each with why it carries no guard.
EXEMPT = {
    "deploy/ic-lib.sh": "a library: ic_retry wraps the caller's $A, and only guarded entry points (ssh.sh, dev.sh, identity.sh, build.sh, test.sh) source it",
    "deploy/release-lib.sh": "a library: released_object is called only by guarded entry points (identity.sh, up.sh); manifest.sh and verify-release.sh use its git half",
    "boot.sh": "user data of every machine, under its instance role: reads the cache bucket at each boot, where a new sts call would add a network round trip and a failure to every job's start",
    "deploy/listener-boot.sh": "the listener's user data at boot, under its instance role: associates the Elastic IP and fetches the release, and a new failure here leaves no listener",
    "deploy/canary-install.sh": "runs as root on the listener at boot and at each release, under its role: a failure would stop the canary's install",
    "deploy/health.sh": "the listener's systemd health timer: its one call asks to be replaced, and a new failure there would keep a dead listener alive",
    "deploy/sync.sh": "the listener's systemd timer: fetches config.json from the release bucket under the role, and a failed sts would stop config updates",
    "deploy/identity-host.sh": "runs on an identity host under its instance role (the host at boot, through systemd and pushed by identity.sh, which is guarded)",
    "cache/deploy/machine-up.sh": "run by boot.sh on each machine under its role, exiting 0 on any failure so that a job never waits on it: no new step",
    "cache/proof/run.sh": "a proof run on one pull-fleet machine, as the machine's role and then as keys it mints: it acts as the machine's role by design, so a ci-runners check would fight it",
    "parity/probe.sh": "prints `aws --version` as one fact of the job environment; no AWS call",
}
# `get-caller-identity` appears only here: the check itself, a read of the caller's ARN, and the listener's own probe.
IDENTITY_READS = {
    "deploy/account-lib.sh": "the shell's check",
    "tools/timeline/timeline.py": "the Python check",
    "deploy/identity.sh": "reads the operator's ARN (--query Arn) to name the KMS key's admin; the account is checked first",
    "tools/gate/canaryd.py": "the listener's probe of its own role, which health reads",
}


def read(path):
    with open(path, errors="replace") as fh:
        return fh.read()


def code_lines(path):
    """(line number from 0, text) of each line that is not a comment."""
    return [(i, l) for i, l in enumerate(read(path).split("\n")) if not l.lstrip().startswith("#")]


def scan(root):
    """The files under root (a pull directory) that call AWS, as paths relative to it."""
    found = set()
    paths = []
    for top in SCAN_ROOTS:
        for d, dirs, files in os.walk(os.path.join(root, top)):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            paths += [os.path.join(d, f) for f in files]
    paths += [os.path.join(root, f) for f in SCAN_TOP if os.path.exists(os.path.join(root, f))]
    for p in paths:
        name = os.path.basename(p)
        if name.endswith("_test.sh") or name.endswith("_test.py") or name.startswith("test_"):
            continue
        if not (name.endswith((".sh", ".py")) or name == "superci-logs"):
            continue
        rx = PY_AWS if name.endswith(".py") else SH_AWS
        if any(rx.search(l) for _, l in code_lines(p) if not (name.endswith(".py") and l.lstrip().startswith("def "))):
            found.add(os.path.relpath(p, root))
    return found


def shell_guard_problem(path):
    """Why the shell script does not call require_ci_runners before its first other AWS call, or None."""
    lines = code_lines(path)
    sourced = next((i for i, l in lines if re.match(r"""^\.\s+"?[^"\s]*account-lib\.sh"?\s*$""", l.strip())), None)
    guard = next((i for i, l in lines if l.startswith("require_ci_runners")), None)
    if sourced is None:
        return "does not source account-lib.sh"
    if guard is None:
        return "never calls require_ci_runners at its top level"
    if sourced > guard:
        return "calls require_ci_runners before sourcing account-lib.sh"
    early = [(i + 1, l.strip()) for i, l in lines if i < guard and not re.match(r"^\s*A=", l) and SH_AWS.search(l) and i != sourced]
    if early:
        return f"calls AWS before require_ci_runners, at line {early[0][0]}: {early[0][1][:100]}"
    return None


def shell_py_guard_problem(path):
    lines = code_lines(path)
    guard = next((i for i, l in lines if "timeline.require_ci_runners(" in l), None)
    if guard is None:
        return "never calls timeline.require_ci_runners"
    early = [(i + 1, l.strip()) for i, l in lines if i < guard and SH_AWS.search(l)]
    if early:
        return f"calls AWS before the check, at line {early[0][0]}: {early[0][1][:100]}"
    return None


def py_guard_problem(path):
    lines = [(i, l) for i, l in code_lines(path) if not l.lstrip().startswith("def ")]
    guard = next((i for i, l in lines if "require_ci_runners(" in l), None)
    if guard is None:
        return "never calls require_ci_runners"
    early = [(i + 1, l.strip()) for i, l in lines if i < guard and PY_AWS.search(l)]
    if early:
        return f"calls AWS before require_ci_runners, at line {early[0][0]}: {early[0][1][:100]}"
    return None


def delegates_problem(path):
    """A delegating tool names no aws command of its own, and reads AWS only through timeline.aws."""
    own = [(i + 1, l.strip()) for i, l in code_lines(path) if re.search(r"""["']aws["']""", l)]
    return f"runs aws itself, at line {own[0][0]}: {own[0][1][:100]}" if own else None


def canaryd_problem(path):
    src = read(path)
    branch = src.partition("    if a.s3:\n")[2]
    guard, call = branch.find("require_ci_runners("), branch.find('aws("s3"')
    if guard < 0 or call < 0 or guard > call:
        return "status --s3 does not call require_ci_runners before it reads S3"
    return None


class World:
    """A fake aws (deploy/testdata/aws) and stubs of the other commands a misplaced guard would let run, all logging to one calls.log."""

    def __init__(self, test, account=None):
        self.dir = tempfile.mkdtemp()
        test.addCleanup(lambda: subprocess.run(["rm", "-rf", self.dir]))
        self.bin = os.path.join(self.dir, "bin")
        self.fake = os.path.join(self.dir, "fake")
        os.makedirs(self.bin)
        os.makedirs(os.path.join(self.dir, "home"))
        os.makedirs(self.fake)
        self.log = os.path.join(self.fake, "calls.log")
        open(self.log, "w").close()
        self.script("aws", f'exec "{FAKE_AWS}" "$@"')
        for name in ("ssh", "scp", "gh", "curl", "git", "jq", "sleep"):
            self.script(name, f'echo "{name} $*" >> "$FAKE_AWS/calls.log"; exit 1')
        if account:
            with open(os.path.join(self.fake, "account"), "w") as fh:
                fh.write(account + "\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "SUPERCI_", "GH_", "GITHUB_"))}
        self.env.update(PATH=self.bin + os.pathsep + os.environ["PATH"], FAKE_AWS=self.fake, HOME=os.path.join(self.dir, "home"),
                        AWS_ACCESS_KEY_ID=KEY, AWS_SECRET_ACCESS_KEY=SECRET, AWS_PROFILE="ci-runners",
                        CANARY_STATE_S3="s3://bucket/canary-state/state.json", CANARY_STATE=os.path.join(self.dir, "state"))

    def script(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)

    def calls(self):
        with open(self.log) as fh:
            return [l.rstrip("\n") for l in fh if l.strip()]

    def run(self, argv, timeout=90):
        p = subprocess.run(argv, env=self.env, cwd=self.dir, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout + p.stderr


class ShellFunction(unittest.TestCase):
    def sh(self, world, body):
        return world.run(["bash", "-c", f'. "{LIB}"\n{body}'])

    def test_it_refuses_production_prints_the_account_and_no_key_and_no_other_call_follows(self):
        w = World(self, PRODUCTION)
        rc, out = self.sh(w, 'A="aws --profile ci-runners --region us-east-1"; require_ci_runners; echo REACHED; $A ec2 describe-instances')
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"refusing: account {PRODUCTION} is not ci-runners ({CI_RUNNERS})", out)
        self.assertNotIn("REACHED", out)
        self.assertNotIn(KEY, out)
        self.assertNotIn(SECRET, out)
        self.assertEqual(w.calls(), [f"--profile ci-runners --region us-east-1 {STS}"], "the sts call through the caller's own aws invocation, and nothing after it")

    def test_it_lets_ci_runners_through_and_the_script_goes_on(self):
        w = World(self, CI_RUNNERS)
        rc, out = self.sh(w, 'A="aws --profile ci-runners"; require_ci_runners; echo REACHED; $A ec2 describe-instances')
        self.assertEqual(rc, 0, out)
        self.assertIn("REACHED", out)
        self.assertEqual(w.calls(), [f"--profile ci-runners {STS}", "--profile ci-runners ec2 describe-instances"])

    def test_it_checks_with_the_words_it_is_given_and_with_plain_aws_when_there_is_no_A(self):
        w = World(self, PRODUCTION)
        rc, out = self.sh(w, "require_ci_runners aws --profile other --region us-east-2")
        self.assertNotEqual(rc, 0)
        self.assertEqual(w.calls(), [f"--profile other --region us-east-2 {STS}"])
        w = World(self, PRODUCTION)
        rc, out = self.sh(w, "unset A; require_ci_runners")
        self.assertNotEqual(rc, 0)
        self.assertEqual(w.calls(), [STS])

    def test_a_credential_that_answers_nothing_is_refused_as_no_account(self):
        w = World(self, CI_RUNNERS)
        w.script("aws", 'echo "Unable to locate credentials" >&2; exit 255')
        rc, out = self.sh(w, 'A=aws; require_ci_runners; echo REACHED')
        self.assertNotEqual(rc, 0)
        self.assertIn("refusing: account none is not ci-runners", out)
        self.assertNotIn("REACHED", out)

    def test_a_script_may_choose_the_exit_code(self):
        w = World(self, PRODUCTION)
        rc, _ = self.sh(w, "A=aws; CI_RUNNERS_EXIT=2; require_ci_runners")
        self.assertEqual(rc, 2)

    def test_the_library_and_config_json_name_one_account(self):
        self.assertTrue(os.path.exists(LIB), "deploy/account-lib.sh does not exist")
        with open(os.path.join(PULL, "config.json")) as fh:
            self.assertEqual(json.load(fh)["account"], CI_RUNNERS)
        self.assertIn(f"\nCI_RUNNERS_ACCOUNT={CI_RUNNERS}\n", read(LIB))
        self.assertEqual(T.SUPERCI_ACCOUNT, CI_RUNNERS)


class PythonFunction(unittest.TestCase):
    def call(self, world, aws_cmd):
        self.assertTrue(hasattr(T, "require_ci_runners"), "timeline.py has no require_ci_runners")
        return T.require_ci_runners(aws_cmd, env=world.env)

    def test_it_refuses_production_prints_the_account_and_no_key(self):
        w = World(self, PRODUCTION)
        with self.assertRaises(SystemExit) as e:
            self.call(w, ["aws", "--profile", "ci-runners"])
        self.assertEqual(str(e.exception), f"refusing: account {PRODUCTION} is not ci-runners ({CI_RUNNERS})")
        self.assertEqual(w.calls(), [f"--profile ci-runners {STS}"])

    def test_it_lets_ci_runners_through(self):
        w = World(self, CI_RUNNERS)
        self.assertIsNone(self.call(w, ["aws", "--profile", "ci-runners"]))
        self.assertEqual(w.calls(), [f"--profile ci-runners {STS}"])

    def test_no_answer_and_no_aws_are_refused_as_no_account(self):
        w = World(self, CI_RUNNERS)
        w.script("aws", "exit 255")
        with self.assertRaises(SystemExit) as e:
            self.call(w, ["aws"])
        self.assertIn("account none is not ci-runners", str(e.exception))
        with self.assertRaises(SystemExit) as e:
            self.call(w, ["no-such-aws-binary"])
        self.assertIn("account none is not ci-runners", str(e.exception))

    def test_timelines_first_aws_call_is_the_check_and_a_refusal_makes_no_other_call(self):
        w = World(self, PRODUCTION)
        self.assertTrue(hasattr(T, "require_ci_runners"), "timeline.py has no require_ci_runners")
        T._checked.discard("ci-runners")
        with mock.patch.dict(os.environ, w.env), self.assertRaises(SystemExit):
            T.aws("ci-runners", "ec2", "describe-instances")
        self.assertEqual(w.calls(), [f"--profile ci-runners {STS}"])
        self.assertNotIn("ci-runners", T._checked)


class Enumeration(unittest.TestCase):
    def test_every_script_that_calls_aws_is_a_guarded_entry_point_or_an_exempt_row(self):
        found = scan(PULL)
        loose = sorted(found - set(ENTRIES) - set(EXEMPT))
        self.assertEqual(loose, [], "these call AWS and are neither guarded nor exempt: call require_ci_runners first (deploy/account-lib.sh, "
                                    "or timeline.require_ci_runners), then add the file to ENTRIES; a script that runs on a machine under its instance role is an EXEMPT row with its reason")
        stale = sorted(p for p in EXEMPT if p not in found)
        self.assertEqual(stale, [], "EXEMPT rows of files that no longer call AWS or are gone")
        gone = sorted(p for p in ENTRIES if not os.path.exists(os.path.join(PULL, p)))
        self.assertEqual(gone, [], "ENTRIES rows of files that are gone")
        self.assertLessEqual({p for p, (k, _) in ENTRIES.items() if k in ("shell", "shell-py", "py")}, found, "each guarded entry point is found by the scan")

    def test_a_new_script_that_calls_aws_without_the_guard_is_found_and_failed(self):
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", root]))
        os.makedirs(os.path.join(root, "deploy"))
        os.makedirs(os.path.join(root, "tools", "x"))
        paths = {
            "deploy/new.sh": '#!/bin/bash\nA="aws --profile ci-runners"\n$A s3 ls\n',
            "deploy/plain.sh": "#!/bin/bash\naws ec2 describe-instances\n",
            "tools/x/new.py": 'import subprocess\nsubprocess.run(["aws", "s3", "ls"])\n',
            "deploy/quiet.sh": "#!/bin/bash\n# aws is only named in a comment\necho hello\n",
            "tools/x/insights.py": "import timeline as T\nrows = T.insights('ci-runners', 'us-east-1', 'g', 'q', 0, 1)\n",
        }
        for rel, body in paths.items():
            with open(os.path.join(root, rel), "w") as fh:
                fh.write(body)
        self.assertEqual(scan(root) - set(ENTRIES) - set(EXEMPT), {"deploy/new.sh", "deploy/plain.sh", "tools/x/new.py", "tools/x/insights.py"})
        self.assertIn("never calls require_ci_runners", py_guard_problem(os.path.join(root, "tools/x/new.py")))
        self.assertIn("does not source account-lib.sh", shell_guard_problem(os.path.join(root, "deploy/new.sh")))

    def test_a_guard_placed_after_an_aws_call_is_failed(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", d]))
        late = os.path.join(d, "late.sh")
        with open(late, "w") as fh:
            fh.write('. "$here/account-lib.sh"\nA="aws --profile ci-runners"\n$A ec2 describe-instances\nrequire_ci_runners\n')
        self.assertIn("calls AWS before require_ci_runners, at line 3", shell_guard_problem(late))
        latepy = os.path.join(d, "late.py")
        with open(latepy, "w") as fh:
            fh.write('import subprocess\nsubprocess.run(["aws", "s3", "ls"])\nT.require_ci_runners(["aws"])\n')
        self.assertIn("calls AWS before require_ci_runners, at line 2", py_guard_problem(latepy))

    def test_each_entry_point_calls_the_function_before_its_first_other_aws_call(self):
        checks = {"shell": shell_guard_problem, "shell-py": shell_py_guard_problem, "py": py_guard_problem, "delegates": delegates_problem, "canaryd": canaryd_problem}
        bad = {p: checks[kind](os.path.join(PULL, p)) for p, (kind, _) in sorted(ENTRIES.items()) if checks[kind](os.path.join(PULL, p))}
        self.assertEqual(bad, {})

    def test_no_script_holds_an_identity_check_of_its_own(self):
        holders = set()
        for p in sorted(scan(PULL) | set(ENTRIES)):
            if any("get-caller-identity" in l for _, l in code_lines(os.path.join(PULL, p))):
                holders.add(p)
        self.assertEqual(sorted(holders - set(IDENTITY_READS)), [], "an inline sts check: call require_ci_runners instead")
        for p in ("deploy/account-lib.sh", "tools/timeline/timeline.py"):
            self.assertIn("get-caller-identity", read(os.path.join(PULL, p)))
        # identity.sh asks sts only for the caller's ARN, never for the account
        self.assertEqual([l.strip() for _, l in code_lines(os.path.join(PULL, "deploy/identity.sh")) if "get-caller-identity" in l and "--query Arn" not in l], [])
        # the number is compared to in no entry point: only the lib and timeline.py name it
        for p in sorted(set(ENTRIES) - set(IDENTITY_READS)):
            for i, l in code_lines(os.path.join(PULL, p)):
                self.assertNotRegex(l, rf"""=\s*"?{CI_RUNNERS}\b""", f"{p}:{i + 1} holds an account check of its own")


class EachEntryPointUnderForeignKeys(unittest.TestCase):
    """Each entry point, run with a fake aws whose credentials are production's: it exits non-zero having made the sts call and no other,
    so a guard placed after an AWS call (or none) shows as a second line in the fake's log."""

    def run_entry(self, rel, argv):
        w = World(self, PRODUCTION)
        argv = [a.replace(TMP, w.dir) for a in argv]
        path = os.path.join(PULL, rel)
        cmd = ["python3", "-I", path] + argv if rel.endswith(".py") else ["bash", path] + argv
        rc, out = w.run(cmd)
        calls = w.calls()
        self.assertNotEqual(rc, 0, f"{rel} {argv} ran on production's account\n{out[-600:]}")
        self.assertTrue(calls, f"{rel} {argv} made no sts call, so nothing checked the account\n{out[-600:]}")
        self.assertTrue(all(STS in c for c in calls), f"{rel} {argv} made a call besides sts: {calls}\n{out[-600:]}")
        self.assertNotIn(KEY, out)
        self.assertNotIn(SECRET, out)

    def test_each(self):
        for rel, (kind, argv) in sorted(ENTRIES.items()):
            for args in [argv] + EXTRA_RUNS.get(rel, []):
                with self.subTest(entry=rel, args=args[:2]):
                    self.run_entry(rel, args)


if __name__ == "__main__":
    unittest.main(verbosity=2)
