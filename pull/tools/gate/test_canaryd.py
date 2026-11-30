"""canaryd.py: canary.sh on the listener's timers, with its state on disk. The real canary.sh and canaryd.py run over stubs of gh (SUPERCI_JOBS as
a file, its updated_at beside it), aws (S3 as a directory, CloudWatch as a log) and gate.py; the listener's token endpoint is test_gate's stub."""
import configparser
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_gate as TG  # noqa: E402  (its token stubs; importing it runs none of its tests here)
import canaryd as D  # noqa: E402

DEPLOY = os.path.join(HERE, "..", "..", "deploy")
KEEP = "print('canary @JOB@: KEEP')\n"
HARM = "print('canary @JOB@: FAIL wall p90 1.9x')\nraise SystemExit(3)\n"

GH = r"""#!/bin/sh
printf '%s\t%s\n' "${GH_TOKEN-UNSET}" "$*" >> "$GHLOG"
case "$*" in
  "variable "*) if [ -n "${CRASH_BEFORE_WRITE-}" ] && [ ! -e "$CRASH_BEFORE_WRITE" ]; then touch "$CRASH_BEFORE_WRITE"; crash; fi
    [ -n "${GH_LEAK_ON_WRITE-}" ] && { echo "HTTP 401: Bad credentials for token $GH_TOKEN" >&2; exit 1; } ;;
esac
case "$*" in
  *rate_limit*) echo "${APP_REMAINING:-4000}" ;;
  *actions/variables/SUPERCI_JOBS*)
    [ -e "$JOBS" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
    case "$*" in
      *"--jq .value"*) cat "$JOBS" ;;
      *) printf '{"name":"SUPERCI_JOBS","value":%s,"updated_at":"%s"}\n' "$(jq -Rs . < "$JOBS")" "$(cat "$JOBS.updated")" ;;
    esac ;;
  "variable set"*) for a; do last=$a; done; printf %s "$last" > "$JOBS"; date -u +%Y-%m-%dT%H:%M:%SZ > "$JOBS.updated"
    if [ -n "${CRASH_ON_WRITE-}" ] && [ ! -e "$CRASH_ON_WRITE" ]; then touch "$CRASH_ON_WRITE"; crash; fi
    [ -n "${HANG_ON_WRITE-}" ] && /bin/sleep "${HANG_SECONDS:-60}"
    echo ok ;;
  "variable delete"*) rm -f "$JOBS"
    if [ -n "${CRASH_ON_WRITE-}" ] && [ ! -e "$CRASH_ON_WRITE" ]; then touch "$CRASH_ON_WRITE"; crash; fi
    [ -n "${HANG_ON_WRITE-}" ] && /bin/sleep 60
    echo ok ;;
  --version) echo "gh version 2.62.0 (stub)" ;;
  *) echo '{}' ;;
esac
"""
# The host dies here: canaryd.py (found up the process tree) and canary.sh's whole group (this gh, the shell, the gate) are killed at once.
CRASH = r"""#!/bin/sh
p=$$
while [ "$p" -gt 1 ]; do
  p=$(awk '{print $4}' /proc/$p/stat)
  case "$(tr '\0' ' ' < /proc/$p/cmdline)" in *canaryd.py*) kill -9 "$p"; break ;; esac
done
kill -9 0
"""
AWS = r"""#!/bin/sh
printf '%s\n' "$*" >> "$AWSLOG"
case "$*" in
  *get-caller-identity*) echo "${STS_ACCOUNT:-243891825325}" ;;
  *"s3 cp "*) shift 4; mode=$1; src=$2; dst=$3
    # As the real CLI (measured on the listener, Nov 29): --quiet prints no error at all, --only-show-errors prints only errors.
    err() { [ "$mode" = --quiet ] || echo "$1" >&2; exit 1; }
    case "$src $dst" in
      "s3://"*" -") f="$S3/${src#s3://}"
        [ -e "$FAIL_S3_READ" ] && err "download failed: $src to - An error occurred (AccessDenied) when calling the GetObject operation: Access Denied"
        [ -e "$f" ] || err "download failed: $src to - An error occurred (404) when calling the HeadObject operation: Not Found"; cat "$f" ;;
      *" s3://"*) f="$S3/${dst#s3://}"
        [ -e "$FAIL_S3_WRITE" ] && err "upload failed: $src to $dst An error occurred (AccessDenied) when calling the PutObject operation: Access Denied"
        mkdir -p "$(dirname "$f")"; cp "$src" "$f" ;;
    esac ;;
  *put-metric-data*) [ -e "$FAIL_METRICS" ] && { echo "throttled" >&2; exit 1; }
    case "$*" in *'"MetricName": "Bad"'*) echo "An error occurred (InvalidParameterValue) when calling the PutMetricData operation: The value x for parameter MetricData.member.1.Value is invalid." >&2; exit 254 ;; esac
    while [ $# -gt 0 ]; do [ "$1" = --metric-data ] && printf '%s\n' "$2" >> "$METRICS"; shift; done ;;
  *"cloudwatch describe-alarms --region us-east-1 --alarm-name-prefix superci-pull- --max-items 1") [ -e "$FAIL_ALARMS" ] && {
      echo "An error occurred (AccessDenied) when calling the DescribeAlarms operation: not authorized to perform: cloudwatch:DescribeAlarms" >&2; exit 254; }
    echo '{"MetricAlarms": []}' ;;
  *) echo "stub aws: no such call" >&2; exit 1 ;;
esac
"""


class Listener(unittest.TestCase):
    """A listener's canary: the tree as canary-install.sh lays it out, its state directory, and SUPERCI_JOBS."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin, self.root = os.path.join(self.tmp, "bin"), os.path.join(self.tmp, "opt")
        for d in (self.bin, os.path.join(self.root, "gate"), os.path.join(self.root, "timeline")):
            os.makedirs(d)
        for name, body in {"gh": GH, "crash": CRASH, "aws": AWS, "sleep": "#!/bin/sh\nexec /bin/sleep 0.1\n"}.items():
            self.write(os.path.join(self.bin, name), body, 0o755)
        for f in ("canary.sh", "canaryd.py", "keymap.py", "readmodel.py", "keys.json", "coroute.py", "coroute.json", "measure_only.json"):
            if os.path.exists(os.path.join(HERE, f)):  # (a tree from before the key map has the first two)
                shutil.copy(os.path.join(HERE, f), os.path.join(self.root, "gate", f))
        shutil.copy(os.path.join(HERE, "..", "timeline", "apptoken.py"), os.path.join(self.root, "timeline", "apptoken.py"))
        shutil.copy(os.path.join(HERE, "..", "timeline", "timeline.py"), os.path.join(self.root, "timeline", "timeline.py"))
        self.gate(KEEP)
        t = self.tmp
        self.env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "SUPERCI_PERSONAL_TOKEN", "EVERY")}
        self.env.update(PATH=self.bin + os.pathsep + os.environ["PATH"], SUPERCI_TEST="1", SUPERCI_APP_TOKEN_CMD=TG.TOKEN_SCOPED,
                        GHLOG=f"{t}/gh.log", AWSLOG=f"{t}/aws.log", METRICS=f"{t}/metrics", FAIL_METRICS=f"{t}/fail-metrics", S3=f"{t}/s3",
                        JOBS=f"{t}/jobs.json", CANARY_STATE=f"{t}/state", CANARY_STATE_S3="s3://bucket/canary-state/state.json",
                        EVERY="600", GATE_CALLS=f"{t}/gate-calls", FAIL_S3_READ=f"{t}/fail-s3-read", FAIL_S3_WRITE=f"{t}/fail-s3-write", FAIL_ALARMS=f"{t}/fail-alarms", CANARY_MIN_FREE_MB="0",
                        CANARY_LISTENER_STATE=f"{t}/listener-state.json",  # the listener's /state, as a file: not capped, unless a test says so
                        CANARY_LISTENER_LOG=f"{t}/listener.jsonl")  # its log, empty: no job.record, so the fast rule has nothing to judge, unless a test says so
        open(self.env["GHLOG"], "w").close()
        open(self.env["CANARY_LISTENER_LOG"], "w").close()
        self.listener()

    def write(self, path, body, mode=0o644):
        with open(path, "w") as fh:
            fh.write(body)
        os.chmod(path, mode)

    def gate(self, body, crash_first=False):
        """gate.py: logs each call's job, then runs body (@JOB@: the job); crash_first kills the host in its first call."""
        head = "import os, subprocess, sys\njob = sys.argv[sys.argv.index('job') + 1]\nopen(os.environ['GATE_CALLS'], 'a').write(job + '\\n')\n"
        if crash_first:
            head += "m = os.environ['GATE_CALLS'] + '.crashed'\nif not os.path.exists(m):\n    open(m, 'w').close()\n    subprocess.run(['crash'])\n"
        self.write(os.path.join(self.root, "gate", "gate.py"), head + body.replace("@JOB@", "' + job + '"))

    def route(self, value, updated="2026-11-28T03:45:12Z"):
        if value is None:
            os.remove(self.env["JOBS"])
            return
        self.write(self.env["JOBS"], value)
        self.write(self.env["JOBS"] + ".updated", updated + "\n")

    def listener(self, capped=False, stopped=(), name="listener-state.json"):
        """The listener's /state (Status in pull/server.go) as a file in the tmp dir; its path. `stopped` names the dispatch sets past the hard stop."""
        body = {"budget": {}, "spend": {"day": "2026-11-29", "day_usd": 150.0 if capped else 20.0, "month_usd": 900.0, "daily_cap": 100.0, "monthly_cap": 4000.0,
                                        "capped": capped},
                "sets": [], "dispatch": [{"set": s, "stopped": s in stopped, "capped": capped} for s in ("unit-tests-2cpu", "unit-tests-4cpu")]}
        f = os.path.join(self.tmp, name)
        self.write(f, json.dumps(body))
        return f

    def serve(self, status=200, body=b"", delay=0):
        """A stand-in for the listener's admin endpoint on a free local port; its /state URL."""
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(h):
                time.sleep(delay)
                h.send_response(status)
                h.send_header("Content-Length", str(len(body)))
                h.end_headers()
                h.wfile.write(body)

            def log_message(h, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.handle_error = lambda *args: None  # a client that gave up on the slow one
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}/state"

    def canaryd(self, *args, **extra):
        p = subprocess.run([sys.executable, "-B", os.path.join(self.root, "gate", "canaryd.py"), *args], env=dict(self.env, **extra),
                           capture_output=True, text=True, timeout=120)
        return p

    def state(self):
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            return json.load(fh)

    def gate_calls(self):
        try:
            with open(self.env["GATE_CALLS"]) as fh:
                return fh.read().split()
        except FileNotFoundError:
            return []

    def writes(self):
        with open(self.env["GHLOG"]) as fh:
            return [line for line in fh if "\tvariable " in line]

    def metrics(self, name=None):
        try:
            with open(self.env["METRICS"]) as fh:
                data = [d for line in fh for d in json.loads(line)]
        except FileNotFoundError:
            return []
        return [d for d in data if name is None or d["MetricName"] == name]

    def systemctl(self, timers="active"):
        """systemd as health asks it: the timers' state, and the probe unit run as `canaryd.py probe` with the test's environment."""
        canaryd = os.path.join(self.root, "gate", "canaryd.py")
        self.write(os.path.join(self.bin, "systemctl"), f'#!/bin/sh\ncase "$1 $2" in\n  "start superci-canary-probe.service") exec {sys.executable} -B {canaryd} probe > /dev/null ;;\n'
                   f'  "is-active "*.timer) echo {timers} ;;\n  *) echo inactive ;;\nesac\n', 0o755)

    def age(self, key, seconds):
        """Moves the key's last tick into the past, as if seconds had gone by since it ended."""
        path = os.path.join(self.env["CANARY_STATE"], "state.json")
        s = self.state()
        k = s["keys"][key]
        k["last"]["at"] = D.iso(D.epoch(k["last"]["at"]) - seconds)
        self.write(path, json.dumps(s))


class Observe(Listener):
    def test_a_routed_key_gets_since_from_the_write_that_listed_it(self):
        self.route('["test-go"]', "2026-11-28T03:45:12Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.route('["test-go","unit-tests@50"]', "2026-11-28T17:51:33Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        k = self.state()["keys"]
        self.assertEqual((k["test-go"]["since"], k["unit-tests"]["since"], k["unit-tests"]["entry"]),
                         ("2026-11-28T03:45:12Z", "2026-11-28T17:51:33Z", "unit-tests@50"))
        self.assertIn("first observation", k["test-go"]["since_by"], "a key already listed when the canary first looks: its SINCE may be late, and it says so")
        self.assertEqual(k["unit-tests"]["since_by"], "SUPERCI_JOBS updated_at: the write that listed it")

    def test_a_new_percent_is_a_new_routing_and_a_key_that_leaves_is_unlisted(self):
        self.route('["unit-tests@10"]', "2026-11-28T10:00:00Z")
        self.canaryd("observe")
        self.route('["unit-tests@50"]', "2026-11-28T12:00:00Z")
        self.canaryd("observe")
        self.assertEqual(self.state()["keys"]["unit-tests"]["since"], "2026-11-28T12:00:00Z", "a split's window restarts at its new percent")
        self.route(None)
        self.canaryd("observe")
        self.assertFalse(self.state()["keys"]["unit-tests"]["listed"])

    def test_the_operators_since_stands_before_and_after_observe_sees_the_key(self):
        self.assertEqual(self.canaryd("since", "mind-snapshot@50", "2026-11-28T17:51:33Z").returncode, 0)
        self.route('["mind-snapshot@50"]', "2026-11-28T20:00:00Z")
        self.canaryd("observe")
        k = self.state()["keys"]["mind-snapshot"]
        self.assertEqual((k["since"], k["entry"], k["listed"]), ("2026-11-28T17:51:33Z", "mind-snapshot@50", True))
        self.canaryd("since", "mind-snapshot", "2026-11-28T17:00:00Z")
        self.canaryd("observe")
        self.assertEqual(self.state()["keys"]["mind-snapshot"]["since"], "2026-11-28T17:00:00Z")
        self.assertNotEqual(self.canaryd("since", "x", "yesterday").returncode, 0, "a SINCE is YYYY-MM-DDTHH:MM:SSZ")

    def test_an_unread_variable_keeps_the_keys_and_says_why(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        p = self.canaryd("observe", SUPERCI_APP_TOKEN_CMD=TG.TOKEN_DOWN)
        self.assertEqual(p.returncode, 1)
        s = self.state()
        self.assertTrue(s["keys"]["test-go"]["listed"])
        self.assertIn("no GitHub App token", s["observe_error"]["why"])


class Schedule(Listener):
    def test_the_first_check_comes_at_once_then_one_every_every_seconds(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.assertEqual(self.canaryd("tick").returncode, 0)
        self.assertEqual(self.gate_calls(), ["test-go"], "checked in the first tick after it was routed")
        self.canaryd("tick")
        self.assertEqual(self.gate_calls(), ["test-go"], "not again before EVERY")
        self.age("test-go", 590)  # (the state keeps whole seconds, and each run takes some: 590 s stays clear of 600)
        self.canaryd("tick")
        self.assertEqual(self.gate_calls(), ["test-go"], "590 s after the last tick ended is still early")
        self.age("test-go", 10)
        self.canaryd("tick")
        self.assertEqual(self.gate_calls(), ["test-go", "test-go"])
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["last"]["outcome"], k["nocheck"]), ("keep", 0))
        self.assertIn("canary test-go: KEEP", k["last_check"]["verdict"])

    def test_each_key_is_checked_with_its_own_since_and_entry(self):
        self.route('["test-go","unit-tests@50"]')
        self.canaryd("observe")
        self.canaryd("since", "test-go", "2026-11-28T03:45:12Z")
        self.write(os.path.join(self.root, "gate", "gate.py"),
                   "import os, sys\nopen(os.environ['GATE_CALLS'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\nprint('canary: KEEP')\n")
        self.canaryd("tick")
        with open(self.env["GATE_CALLS"]) as fh:
            calls = fh.read().splitlines()
        self.assertEqual(len(calls), 2, calls)
        go, ut = sorted(calls, key=lambda c: "unit-tests" in c)
        self.assertIn("job test-go", go)
        self.assertIn("--since 2026-11-28T03:45:12Z --baseline-until 2026-11-28T03:45:12Z", go)
        self.assertIn("job unit-tests", ut)
        self.assertIn("--split 50", ut)

    def test_every_keeps_its_floor_of_600(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        p = self.canaryd("tick", EVERY="599")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("EVERY under 600", p.stderr)
        self.assertEqual(self.gate_calls(), [])

    def test_a_tick_with_no_check_counts_and_the_count_is_a_metric(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        for i in range(3):
            self.canaryd("tick", APP_REMAINING="100")
            self.age("test-go", 600)
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["nocheck"], k["last"]["outcome"]), (3, "nocheck"))
        self.assertIn("100 GitHub reads left", k["last"]["text"], "canary.sh's floor of 1,500 still decides")
        self.assertEqual([d["Value"] for d in self.metrics("CanaryNoCheckTicks")], [1, 2, 3])
        self.assertEqual(self.gate_calls(), [])
        self.canaryd("tick")
        self.assertEqual(self.state()["keys"]["test-go"]["nocheck"], 0, "a check ends the run of ticks with none")

    def test_a_canary_sh_that_refuses_to_start_is_a_tick_with_no_check(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.canaryd("tick", SUPERCI_APP_TOKEN_CMD=TG.TOKEN_DOWN)
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["nocheck"], k["last"]["outcome"]), (1, "nocheck"))
        self.assertIn("refusing: no GitHub App token", k["last"]["text"])


class Rollback(Listener):
    def test_a_harm_rolls_back_only_that_key_and_is_kept_with_its_gate_line(self):
        self.route('["test-go","verify-tools@50"]')
        self.canaryd("observe")
        self.gate("print('canary ' + job + ': FAIL wall p90 1.9x' if job == 'test-go' else 'canary ' + job + ': KEEP')\nraise SystemExit(3 if job == 'test-go' else 0)\n")
        self.canaryd("tick")
        with open(self.env["JOBS"]) as fh:
            self.assertEqual(fh.read(), '["verify-tools@50"]')
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["listed"], k["last"]["outcome"], len(k["rollbacks"])), (False, "rollback", 1))
        self.assertIn("FAIL wall p90 1.9x", k["rollbacks"][0]["line"])
        self.assertEqual((k["rollbacks"][0]["before"], k["rollbacks"][0]["after"]), ('["test-go","verify-tools@50"]', '["verify-tools@50"]'))
        self.assertEqual([(d["Value"], d["Dimensions"]) for d in self.metrics("CanaryRollback")], [(1, [{"Name": "Job", "Value": "test-go"}])])
        self.assertEqual(self.state()["keys"]["verify-tools"]["last"]["outcome"], "keep")

    def test_a_metric_cloudwatch_refuses_stays_in_the_outbox_and_is_sent_once_later(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        self.write(self.env["FAIL_METRICS"], "")
        self.canaryd("tick")
        self.assertEqual(self.metrics(), [])
        self.assertIn("CanaryRollback", [d["MetricName"] for d in self.state()["outbox"]])
        os.remove(self.env["FAIL_METRICS"])
        self.canaryd("tick")
        self.canaryd("tick")
        self.assertEqual(len(self.metrics("CanaryRollback")), 1)
        self.assertEqual(self.state()["outbox"], [])


class Metrics(Listener):
    def test_a_datum_cloudwatch_calls_invalid_is_dropped_and_blocks_no_other(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        path = os.path.join(self.env["CANARY_STATE"], "state.json")
        s = self.state()
        s["outbox"] = [{"MetricName": "Bad", "Value": 1, "Unit": "Count", "Timestamp": D.iso(time.time())}]
        self.write(path, json.dumps(s))
        p = self.canaryd("tick")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.metrics("CanaryRollback")), 1, "the rollback's datum went out though the batch it was in was refused")
        self.assertEqual(len(self.metrics("CanaryRun")), 1)
        self.assertEqual((self.metrics("Bad"), self.state()["outbox"]), ([], []))
        dropped = [r for r in self.state()["recent"] if r["outcome"] == "metric-dropped"]
        self.assertEqual([(r["metric"], "InvalidParameterValue" in r["text"]) for r in dropped], [("Bad", True)])

    def test_a_throttle_keeps_every_datum_for_the_next_tick(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.write(self.env["FAIL_METRICS"], "")
        self.canaryd("tick")
        kept = len(self.state()["outbox"])
        self.assertGreaterEqual(kept, 2)
        self.assertNotIn("metric-dropped", [r["outcome"] for r in self.state()["recent"]])
        os.remove(self.env["FAIL_METRICS"])
        self.canaryd("tick")
        self.assertEqual(self.state()["outbox"], [])
        self.assertEqual(len(self.metrics("CanaryRun")), 2)


class Resume(Listener):
    """A restart, a crash or a release in the middle of a tick: the next tick picks up with no gap and no second rollback."""

    def assert_one_rollback(self):
        self.assertEqual(len(self.writes()), 1, self.writes())
        k = self.state()["keys"]["test-go"]
        self.assertEqual((len(k["rollbacks"]), k["listed"], k["inflight"]), (1, False, None), k)
        self.assertEqual(len(self.metrics("CanaryRollback")), 1)

    def test_dying_after_the_rollback_write_and_before_its_line_keeps_one_rollback(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        died = self.canaryd("tick", CRASH_ON_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.assertFalse(os.path.exists(self.env["JOBS"]), "the rollback's write landed before the crash")
        self.assertIsNotNone(self.state()["keys"]["test-go"]["inflight"])
        self.canaryd("tick")
        self.canaryd("tick")
        self.assert_one_rollback()
        self.assertIn("the tick died during this rollback", self.state()["keys"]["test-go"]["rollbacks"][0]["line"])

    def test_dying_after_canary_sh_finished_and_before_its_lines_were_kept_keeps_one_rollback(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        wrapper = os.path.join(self.tmp, "canary-then-die.sh")
        self.write(wrapper, f'bash {os.path.join(self.root, "gate", "canary.sh")} "$@"\nkill -9 $PPID\n', 0o755)
        died = self.canaryd("tick", CANARY_SH=wrapper)
        self.assertEqual(died.returncode, -9, died.stderr)
        self.canaryd("tick")
        self.canaryd("tick")
        self.assert_one_rollback()
        self.assertIn("FAIL wall p90 1.9x", self.state()["keys"]["test-go"]["rollbacks"][0]["line"])

    def test_a_result_line_the_crash_cut_short_is_skipped(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        wrapper = os.path.join(self.tmp, "canary-cut-then-die.sh")
        self.write(wrapper, f'bash {os.path.join(self.root, "gate", "canary.sh")} "$@"\nprintf \'{{"outcome": "verd\' >> "$RESULT"\nkill -9 $PPID\n', 0o755)
        self.assertEqual(self.canaryd("tick", CANARY_SH=wrapper).returncode, -9)
        p = self.canaryd("tick")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_one_rollback()

    def test_dying_in_the_middle_of_a_check_checks_again_at_once(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(KEEP, crash_first=True)
        died = self.canaryd("tick")
        self.assertEqual(died.returncode, -9, died.stderr)
        self.canaryd("tick")
        self.assertEqual(self.gate_calls(), ["test-go", "test-go"], "the next tick checks it, not EVERY later")
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["last"]["outcome"], k["inflight"], k["nocheck"]), ("keep", None, 0))
        self.assertIn("interrupted", [r["outcome"] for r in self.state()["recent"]])

    def test_a_replaced_host_starts_from_the_copy_in_s3(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.canaryd("since", "test-go", "2026-11-28T03:45:12Z")
        self.canaryd("tick")
        shutil.rmtree(self.env["CANARY_STATE"])
        self.canaryd("tick")
        s = self.state()
        self.assertEqual(s["restored"]["from"], "s3://bucket/canary-state/state.json")
        self.assertEqual(s["keys"]["test-go"]["since"], "2026-11-28T03:45:12Z")
        self.assertEqual(self.gate_calls(), ["test-go"], "its schedule came with it: no check before EVERY")


class Settle(Listener):
    """A check that ended without its result kept (the tick died, or it ran past the cap): a rollback is recorded only when SUPERCI_JOBS
    answers that the key is gone and the canary's own write would leave it so."""

    def test_a_harm_whose_rollback_read_fails_is_no_rollback_and_is_checked_again_at_once(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        died = self.canaryd("tick", CRASH_BEFORE_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.assertTrue(os.path.exists(self.env["JOBS"]), "the host died before the rollback's write")
        self.canaryd("tick", SUPERCI_APP_TOKEN_CMD=TG.TOKEN_DOWN)
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["rollbacks"], k["listed"], k["inflight"]), ([], True, None), "SUPERCI_JOBS did not answer: no rollback is recorded")
        self.assertEqual(self.metrics("CanaryRollback"), [])
        self.assertIn("interrupted", [r["outcome"] for r in self.state()["recent"]])
        self.age("test-go", 600)
        self.canaryd("tick")
        k = self.state()["keys"]["test-go"]
        self.assertEqual((len(k["rollbacks"]), k["listed"]), (1, False), "checked again once the read answers, and rolled back once")
        self.assertEqual(len(self.metrics("CanaryRollback")), 1)
        self.assertFalse(os.path.exists(self.env["JOBS"]))

    def test_an_unset_variable_while_other_keys_were_listed_is_not_the_canarys_rollback(self):
        self.route('["test-go","verify-tools@50"]')
        self.canaryd("observe")
        self.gate("print('canary ' + job + (': FAIL wall p90 1.9x' if job == 'test-go' else ': KEEP'))\nraise SystemExit(3 if job == 'test-go' else 0)\n")
        self.assertEqual(self.canaryd("tick", CRASH_BEFORE_WRITE=os.path.join(self.tmp, "crashed")).returncode, -9)
        self.route(None)  # `canary.sh unset` by hand: every job back to Blacksmith, which this rollback (of test-go alone) would not write
        self.canaryd("tick")
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["rollbacks"], k["listed"], k["last"]["outcome"]), ([], False, "gone"), k)
        self.assertEqual(self.metrics("CanaryRollback"), [])
        self.assertIn("not a rollback of the canary's", next(r for r in self.state()["recent"] if r.get("key") == "test-go" and r["outcome"] == "gone")["text"])

    def test_a_harm_whose_write_never_landed_is_checked_again_at_once_and_rolled_back_once(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        self.assertEqual(self.canaryd("tick", CRASH_BEFORE_WRITE=os.path.join(self.tmp, "crashed")).returncode, -9)
        self.canaryd("tick")
        self.canaryd("tick")
        k = self.state()["keys"]["test-go"]
        self.assertEqual((len(k["rollbacks"]), k["listed"], k["inflight"]), (1, False, None), k)
        self.assertEqual(self.gate_calls(), ["test-go", "test-go"], "the key was still listed: checked again at once, not EVERY later")
        self.assertEqual(len(self.writes()), 2, "the write the crash cut off, and the one that landed")
        self.assertEqual(len(self.metrics("CanaryRollback")), 1)

    def test_a_check_stopped_at_the_cap_after_its_rollback_write_keeps_that_rollback(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        p = self.canaryd("tick", HANG_ON_WRITE="1", CANARY_CHECK_TIMEOUT="5")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(self.env["JOBS"]), "the rollback's write landed before the check was stopped")
        k = self.state()["keys"]["test-go"]
        self.assertEqual((len(k["rollbacks"]), k["listed"], k["inflight"]), (1, False, None), k)
        self.assertIn("the check was stopped at 5 s during this rollback", k["rollbacks"][0]["line"])
        self.assertEqual(len(self.metrics("CanaryRollback")), 1)
        self.canaryd("tick")
        self.assertEqual(len(self.writes()), 1)

    def test_a_check_stopped_at_the_cap_before_its_verdict_is_checked_again_at_once(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.write(os.path.join(self.root, "gate", "gate.py"), "import os, time\nopen(os.environ['GATE_CALLS'], 'a').write('test-go\\n')\n"
                   "m = os.environ['GATE_CALLS'] + '.hung'\nif not os.path.exists(m):\n    open(m, 'w').close()\n    time.sleep(60)\nprint('canary test-go: KEEP')\n")
        p = self.canaryd("tick", CANARY_CHECK_TIMEOUT="3")
        self.assertEqual(p.returncode, 0, p.stderr)
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["last"], k["nocheck"], k["inflight"]), (None, 1, None), k)
        self.assertIn("ran past 3 s", self.state()["recent"][-1]["text"])
        self.canaryd("tick")
        self.assertEqual(self.gate_calls(), ["test-go", "test-go"], "the next tick checks it, not EVERY later")
        self.assertEqual(self.state()["keys"]["test-go"]["last"]["outcome"], "keep")

    def test_a_first_install_with_no_state_and_no_copy_in_s3_starts_empty_and_writes_the_first_copy(self):
        # Nov 29, the first release of the canary: no state.json on the host and none in S3. S3's 404 is the one answer that
        # starts the state empty; read through --quiet it came back with no text, every run stopped as unready, and nothing
        # ever wrote the first state.
        copy = os.path.join(self.env["S3"], "bucket", "canary-state", "state.json")
        self.assertFalse(os.path.exists(copy))
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("could not be read", p.stderr)
        self.assertIsNone(self.state()["restored"], "a first install restores nothing")
        self.assertTrue(os.path.exists(copy), "and its state is copied to S3")

    def test_a_refused_copy_to_s3_says_why(self):
        self.write(self.env["FAIL_S3_WRITE"], "")
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("state not copied to s3://bucket/canary-state/state.json: upload failed:", p.stderr)
        self.assertIn("(AccessDenied)", p.stderr)

    def test_a_host_with_no_state_that_cannot_read_its_copy_in_s3_changes_nothing_and_restores_later(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.canaryd("since", "test-go", "2026-11-28T03:45:12Z")
        self.canaryd("tick")
        copy = os.path.join(self.env["S3"], "bucket", "canary-state", "state.json")
        with open(copy) as fh:
            before = fh.read()
        shutil.rmtree(self.env["CANARY_STATE"])
        self.write(self.env["FAIL_S3_READ"], "")
        p = self.canaryd("tick")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("could not be read", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.env["CANARY_STATE"], "state.json")), "no state started from nothing")
        with open(copy) as fh:
            self.assertEqual(fh.read(), before, "and the copy in S3 is not written over")
        self.assertEqual(self.gate_calls(), ["test-go"])
        os.remove(self.env["FAIL_S3_READ"])
        self.canaryd("tick")
        s = self.state()
        self.assertEqual((s["restored"]["from"], s["keys"]["test-go"]["since"]), ("s3://bucket/canary-state/state.json", "2026-11-28T03:45:12Z"))


class Disk(Listener):
    """The canary's use of the listener's root volume is bounded."""

    def test_the_gates_cache_is_a_directory_of_its_own_pruned_by_age_and_by_size(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.write(os.path.join(self.root, "gate", "gate.py"), "import os, sys\nopen(os.environ['GATE_CALLS'], 'a').write(' '.join(sys.argv[1:]) + "
                   "' SUPERCI_TIMELINE_LEGACY=' + os.environ.get('SUPERCI_TIMELINE_LEGACY', '') + '\\n')\nprint('canary test-go: KEEP')\n")
        cache = os.path.join(self.env["CANARY_STATE"], "gate-cache")
        os.makedirs(cache)
        t = time.time()
        for name, age, kb in (("old", 2 * 86400, 1), ("a", 300, 400), ("b", 200, 400), ("c", 100, 400)):
            f = os.path.join(cache, name + ".json")
            with open(f, "wb") as fh:
                fh.write(b"x" * kb * 1024)
            os.utime(f, (t - age, t - age))
        before = os.path.join(self.env["CANARY_STATE"], ".cache", "superci-timeline")  # where 59015a8's gate.py wrote it, under HOME
        os.makedirs(before)
        self.write(os.path.join(before, "x.json"), "{}")
        p = self.canaryd("tick", CANARY_CACHE_MB="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(cache)), ["b.json", "c.json"], "a day old goes, then the oldest until 1 MB")
        self.assertFalse(os.path.exists(before))
        with open(self.env["GATE_CALLS"]) as fh:
            call = fh.read()
        self.assertIn(f"--cache {cache} job test-go", call, "gate.py caches where the prune bounds it")
        self.assertIn("SUPERCI_TIMELINE_LEGACY=0", call, "and never rebuilds a timeline from CloudTrail")

    def test_a_ready_runs_output_directory_ages_out_with_the_rest_and_the_tick_runs(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.write(os.path.join(self.root, "gate", "gate.py"), "print('canary test-go: KEEP')\n")
        old = os.path.join(self.env["CANARY_STATE"], "out", "ready-20261125T000000Z")
        os.makedirs(old)
        self.write(os.path.join(old, "gate-test-go.txt"), "x")
        t = time.time() - 5 * 86400
        for f in (os.path.join(old, "gate-test-go.txt"), old):
            os.utime(f, (t, t))
        p = self.canaryd("tick")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(old), "a ready run's directory under out/ goes after OUT_DAYS like canary.sh's files")
        self.assertIsNotNone(self.state()["ticked"], "and the tick went on to run")

    def test_a_cached_answer_read_again_still_ages_out_a_day_after_it_was_written(self):
        sys.path.insert(0, os.path.join(HERE, "..", "timeline"))
        import timeline as T
        self.route('["test-go"]')
        self.canaryd("observe")
        cache = os.path.join(self.env["CANARY_STATE"], "gate-cache")
        c = T.Cache(cache)
        c.get("actions/runs/1/attempts/1/jobs", lambda: {"jobs": ["first attempt"]})
        [f] = [os.path.join(cache, n) for n in os.listdir(cache)]
        t = time.time()
        os.utime(f, (t - 23 * 3600, t - 23 * 3600))  # written 23 hours ago
        self.assertEqual(c.get("actions/runs/1/attempts/1/jobs", lambda: self.fail("a hit fetches nothing")), {"jobs": ["first attempt"]})
        m = os.stat(f).st_mtime
        os.utime(f, (m - 2 * 3600, m - 2 * 3600))  # two hours go by
        self.assertEqual(self.canaryd("tick").returncode, 0)
        self.assertFalse(os.path.exists(f), "an answer read again is still dropped a day after its write, so a run re-run since is read anew")

    def test_a_tick_under_the_free_space_floor_runs_no_check_and_says_why(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        p = self.canaryd("tick", CANARY_MIN_FREE_MB=str(10**9))
        self.assertEqual(p.returncode, 0, p.stderr)
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["nocheck"], k["last"]["outcome"]), (1, "nocheck"))
        self.assertIn("under the canary's floor of 1000000000 MB", k["last"]["text"])
        self.assertEqual(self.gate_calls(), [])
        self.assertEqual([d["Value"] for d in self.metrics("CanaryNoCheckTicks")], [1])


class Secrets(Listener):
    def test_no_app_token_reaches_the_state_s3_metrics_or_the_logs(self):
        self.route('["test-go","verify-tools@50"]')
        self.canaryd("observe")
        self.gate("print('canary ' + job + (': FAIL wall p90 1.9x' if job == 'test-go' else ': KEEP') + ' ' + os.environ.get('GH_TOKEN', '') + os.environ.get('GITHUB_TOKEN', ''))\n"
                  "raise SystemExit(3 if job == 'test-go' else 0)\n")
        outs = [self.canaryd("tick", GH_LEAK_ON_WRITE="1")]  # GitHub refuses the rollback's write, and its error names the token
        self.assertEqual(self.state()["keys"]["test-go"]["last"]["outcome"], "rollback-failed")
        self.age("test-go", 600)
        outs.append(self.canaryd("tick"))
        self.assertEqual(self.state()["keys"]["test-go"]["last"]["outcome"], "rollback")
        self.systemctl()
        outs += [self.canaryd("status"), self.canaryd("status", "--json"), self.canaryd("health"), self.canaryd("observe")]
        texts = {f"canaryd {i} stdout and stderr": p.stdout + p.stderr for i, p in enumerate(outs)}
        for d in (self.env["CANARY_STATE"], self.env["S3"]):
            for dirpath, _, files in os.walk(d):
                for f in files:
                    with open(os.path.join(dirpath, f), errors="replace") as fh:
                        texts[os.path.join(dirpath, f)] = fh.read()
        with open(self.env["METRICS"]) as fh:
            texts["metrics"] = fh.read()
        self.assertTrue(any("Bad credentials for token <token>" in t for t in texts.values()), "the leaked error was kept, scrubbed")
        for where, text in texts.items():
            for token in (TG.APP_TOKEN, TG.VARS_TOKEN, TG.LIMITS_TOKEN):
                self.assertNotIn(token, text, where)


class Reporting(Listener):
    def test_status_reads_the_state_and_writes_nothing(self):
        self.route('["test-go"]')
        self.canaryd("observe")
        self.gate(HARM)
        self.canaryd("tick")
        before = os.listdir(self.env["CANARY_STATE"])
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            body = fh.read()
        p = self.canaryd("status")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("ROLLED BACK", p.stdout)
        self.assertIn("FAIL wall p90 1.9x", p.stdout)
        self.assertEqual(os.listdir(self.env["CANARY_STATE"]), before)
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            self.assertEqual(fh.read(), body)
        q = self.canaryd("status", "--s3", "--json", CANARY_STATE=os.path.join(self.tmp, "elsewhere"))
        self.assertEqual(json.loads(q.stdout)["keys"]["test-go"]["rollbacks"][0]["line"], self.state()["keys"]["test-go"]["rollbacks"][0]["line"])

    def test_health_fails_on_a_stale_state_and_passes_on_a_fresh_one(self):
        self.systemctl()
        self.route('["test-go"]')
        self.assertEqual(self.canaryd("health").returncode, 1)
        self.canaryd("observe")
        self.canaryd("tick")
        p = self.canaryd("health")
        self.assertEqual(p.returncode, 0, p.stdout)
        s = self.state()
        s["ticked"]["at"] = D.iso(time.time() - 600)
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        p = self.canaryd("health")
        self.assertEqual(p.returncode, 1)
        self.assertIn("the last tick began", p.stdout)
        self.write(os.path.join(self.bin, "systemctl"), '#!/bin/sh\necho inactive\n', 0o755)
        self.assertIn("superci-canary.timer is inactive", self.canaryd("health").stdout)


    def test_health_runs_the_probe_under_the_units_and_fails_on_each_thing_a_check_needs(self):
        self.systemctl()
        self.route('["test-go"]')
        self.canaryd("observe")
        self.canaryd("tick")
        p = self.canaryd("health")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("probe: account 243891825325, describe-alarms, gh version 2.62.0", p.stdout)
        self.write(self.env["FAIL_ALARMS"], "")
        p = self.canaryd("health")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("the probe failed: cloudwatch describe-alarms: An error occurred (AccessDenied)", p.stdout)
        os.remove(self.env["FAIL_ALARMS"])
        p = self.canaryd("health", STS_ACCOUNT="111111111111")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("sts get-caller-identity: 111111111111, not 243891825325", p.stdout)
        self.assertFalse(self.state()["probe"]["ok"])
        self.write(os.path.join(self.bin, "systemctl"), '#!/bin/sh\ncase "$1 $2" in "is-active "*.timer) echo active ;; *) exit 5 ;; esac\n', 0o755)
        self.assertIn("the probe did not run (systemctl start superci-canary-probe.service: exit 5", self.canaryd("health").stdout)


class SpendCap(Listener):
    """The listener's soft cap (spend.capped) or hard stop (a dispatch set stopped): every observe run reads its /state and, when either
    holds, sends every listed key back to Blacksmith in that run, not when a key's check comes due."""

    JOBS = '["test-go","unit-tests@50","verify-tools@10"]'
    KEYS = ["test-go", "unit-tests", "verify-tools"]

    def routed_and_checked(self):
        """All three keys routed and checked once (so none is due again for EVERY seconds)."""
        self.route(self.JOBS)
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.assertEqual(self.canaryd("tick").returncode, 0)
        self.assertEqual(sorted(self.gate_calls()), sorted(self.KEYS))

    def assert_all_rolled_back_once(self):
        self.assertFalse(os.path.exists(self.env["JOBS"]), "SUPERCI_JOBS is deleted: every job is back on Blacksmith")
        self.assertEqual(len(self.writes()), 1, "one write of SUPERCI_JOBS, not one a key")
        s = self.state()
        for key in self.KEYS:
            k = s["keys"][key]
            self.assertEqual((k["listed"], len(k["rollbacks"])), (False, 1), key)
            self.assertEqual(k["rollbacks"][0]["after"], "unset", key)
        self.assertEqual(sorted((d["Dimensions"][0]["Value"], d["Value"]) for d in self.metrics("CanaryRollback")), sorted((k, 1) for k in self.KEYS))
        self.assertIsNone(s.get("cap_inflight"))

    def test_a_capped_listener_rolls_back_every_listed_key_in_one_observe_run_with_no_tick(self):
        self.routed_and_checked()
        self.age("test-go", 60)  # nothing is due: the last checks ended a minute ago and EVERY is 600 s
        with open(self.listener(capped=True), "rb") as fh:
            url = self.serve(body=fh.read())
        p = self.canaryd("observe", CANARY_LISTENER_STATE=url)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_all_rolled_back_once()
        self.assertEqual(sorted(self.gate_calls()), sorted(self.KEYS), "no tick ran: the keys were not due")
        s = self.state()
        self.assertIn("spend.capped", s["keys"]["unit-tests"]["rollbacks"][0]["line"], "the reason is kept with each rollback")
        self.assertEqual(s["keys"]["unit-tests"]["rollbacks"][0]["before"], self.JOBS)
        self.assertIn("spend.capped", s["cap_rollback"]["reason"])
        self.assertEqual(s["cap_rollback"]["keys"], self.KEYS)
        for _ in range(2):  # still capped, SUPERCI_JOBS unset: nothing more to write
            self.assertEqual(self.canaryd("observe", CANARY_LISTENER_STATE=url).returncode, 0)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(len(self.metrics("CanaryRollback")), 3)

    def test_a_listener_under_its_cap_changes_nothing(self):
        self.routed_and_checked()
        before = self.state()
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.writes(), [])
        with open(self.env["JOBS"]) as fh:
            self.assertEqual(fh.read(), self.JOBS)
        s = self.state()
        self.assertEqual([(k["listed"], k["rollbacks"]) for k in s["keys"].values()], [(True, [])] * 3)
        check = s.get("cap_check") or {}
        self.assertEqual((check.get("capped"), check.get("stopped"), check.get("error")), (False, [], None), "the read is recorded: it saw no cap")
        self.assertEqual(self.metrics("CanaryRollback"), [])
        self.assertEqual(s["recent"], before["recent"], "and nothing is said")

    def test_an_unreadable_state_rolls_nothing_back_says_why_and_is_counted(self):
        self.routed_and_checked()
        bad, other = os.path.join(self.tmp, "not-json"), os.path.join(self.tmp, "other")
        self.write(bad, "<html>listener restarting")
        self.write(other, '{"spend": null}')
        cases = {
            "a file that is not JSON": (bad, "JSON"),
            "a file that is not the listener's /state": (other, "spend.capped"),
            "no such file": (os.path.join(self.tmp, "missing"), "No such file"),
            "a 503": (self.serve(status=503, body=b"restarting"), "503"),
            "a refused connection": ("http://127.0.0.1:1/state", "refused"),
        }
        seen = 0
        for name, (source, text) in cases.items():
            with self.subTest(name):
                p = self.canaryd("observe", CANARY_LISTENER_STATE=source)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(self.writes(), [], "an unread /state is no reason to empty SUPERCI_JOBS")
                with open(self.env["JOBS"]) as fh:
                    self.assertEqual(fh.read(), self.JOBS)
                s = self.state()
                self.assertIn(text, (s.get("cap_check") or {}).get("error") or "<no error recorded>")
                self.assertEqual([k["listed"] for k in s["keys"].values()], [True] * 3)
                counted = [d for d in s["outbox"] + self.metrics() if d["MetricName"] == "CanaryCapStateUnreadable"]
                self.assertEqual(len(counted), seen + 1, "one datum each run that could not read it")
                seen += 1
        with self.subTest("a slow endpoint"):
            p = self.canaryd("observe", CANARY_LISTENER_STATE=self.serve(delay=4), CANARY_LISTENER_TIMEOUT="1")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(self.writes(), [])
            self.assertIn("timed out", (self.state().get("cap_check") or {}).get("error") or "<no error recorded>")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        check = self.state().get("cap_check") or {}
        self.assertEqual((check.get("capped"), check.get("error")), (False, None), "a read that answers clears it")

    def test_dying_between_the_write_and_its_record_still_rolls_back_once(self):
        self.routed_and_checked()
        self.listener(capped=True)
        died = self.canaryd("observe", CRASH_ON_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.assertFalse(os.path.exists(self.env["JOBS"]), "the write landed before the crash")
        self.assertIsNotNone(self.state().get("cap_inflight"), "and the state says a rollback was under way")
        self.assertEqual(self.state()["keys"]["test-go"]["rollbacks"], [])
        for _ in range(2):
            p = self.canaryd("observe")
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_all_rolled_back_once()
        self.assertIn("died", self.state()["keys"]["test-go"]["rollbacks"][0]["line"])

    def test_a_write_that_never_landed_is_made_again_once(self):
        self.routed_and_checked()
        self.listener(capped=True)
        died = self.canaryd("observe", CRASH_BEFORE_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.assertTrue(os.path.exists(self.env["JOBS"]), "the host died before the write")
        self.assertEqual(self.state()["keys"]["test-go"]["rollbacks"], [])
        for _ in range(2):
            self.assertEqual(self.canaryd("observe").returncode, 0)
        self.assertEqual(len(self.writes()), 2, "the write the crash cut off, and the one that landed")
        s = self.state()
        self.assertEqual([len(s["keys"][k]["rollbacks"]) for k in self.KEYS], [1, 1, 1])
        self.assertEqual(len(self.metrics("CanaryRollback")), 3)

    def test_a_stopped_dispatch_set_rolls_everything_back_too(self):
        self.routed_and_checked()
        self.listener(capped=False, stopped=("unit-tests-4cpu",))
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_all_rolled_back_once()
        self.assertIn("unit-tests-4cpu", self.state()["keys"]["test-go"]["rollbacks"][0]["line"])

    def test_the_dry_mode_prints_each_rollback_and_writes_nothing(self):
        self.route(self.JOBS)
        capped = self.listener(capped=True, name="capped.json")
        p = self.canaryd("observe", "--dry-run", "--listener-state", capped)
        self.assertEqual(p.returncode, 0, p.stderr)
        for key, entry in zip(self.KEYS, ("test-go", "unit-tests@50", "verify-tools@10")):
            self.assertIn(f"would roll back {key} ({entry})", p.stdout)
        self.assertIn("spend.capped", p.stdout)
        self.assertIn("nothing written", p.stdout)
        self.assertEqual(self.writes(), [])
        with open(self.env["JOBS"]) as fh:
            self.assertEqual(fh.read(), self.JOBS)
        self.assertFalse(os.path.exists(self.env["CANARY_STATE"]), "no state, no lock, no copy in S3")
        self.assertFalse(os.path.exists(self.env["AWSLOG"]))
        self.assertEqual(self.canaryd("observe").returncode, 0)  # a real observe (not capped) makes the state; a dry run leaves it as it is
        files = {f: os.stat(os.path.join(self.env["CANARY_STATE"], f)).st_mtime_ns for f in os.listdir(self.env["CANARY_STATE"])}
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            body = fh.read()
        p = self.canaryd("observe", "--dry-run", "--listener-state", capped)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("would roll back test-go", p.stdout)
        self.assertEqual({f: os.stat(os.path.join(self.env["CANARY_STATE"], f)).st_mtime_ns for f in os.listdir(self.env["CANARY_STATE"])}, files)
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            self.assertEqual(fh.read(), body)
        self.assertEqual(self.writes(), [])
        ok = self.canaryd("observe", "--dry-run", "--listener-state", self.listener(name="ok.json"))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("not capped", ok.stdout)
        self.assertNotIn("would roll back", ok.stdout)
        unread = self.canaryd("observe", "--dry-run", "--listener-state", os.path.join(self.tmp, "missing"))
        self.assertEqual(unread.returncode, 1, "a dry run that cannot read the state says so in its exit code")
        self.assertNotIn("would roll back", unread.stdout)

    def jobs_file(self, body, name="jobs.json"):
        f = os.path.join(self.tmp, name)
        self.write(f, body)
        return f

    def token_touched(self):
        """A token command that leaves a mark and fails: the dry run that reads SUPERCI_JOBS through the App's token touches it."""
        mark = os.path.join(self.tmp, "token-touched")
        cmd = os.path.join(self.tmp, "token-touched.sh")
        self.write(cmd, f"#!/bin/sh\ntouch {mark}\necho 'token refused' >&2\nexit 1\n", 0o755)
        self.env["SUPERCI_APP_TOKEN_CMD"] = cmd
        return mark

    def assert_nothing_written(self):
        self.assertFalse(os.path.exists(self.env["CANARY_STATE"]), "no state, no lock, no copy in S3")
        self.assertEqual(self.writes(), [])
        self.assertFalse(os.path.exists(self.env["AWSLOG"]), "no aws call: no S3 copy, no metric")
        self.assertEqual(self.metrics(), [])
        self.assertEqual(os.path.getsize(self.env["GHLOG"]), 0, "no gh call: no variable read or write")

    def test_the_dry_mode_with_a_jobs_file_uses_it_in_place_of_the_variable(self):
        mark = self.token_touched()  # SUPERCI_JOBS is unset and the token is refused: only the file can give the dry run its keys
        capped = self.listener(capped=True, name="capped.json")
        f = self.jobs_file('["mind-snapshot@50","test-go@50",7,"*","verify-tools"]')
        p = self.canaryd("observe", "--dry-run", "--listener-state", capped, "--jobs-file", f)
        self.assertEqual(p.returncode, 0, p.stderr)
        for key, entry in (("mind-snapshot", "mind-snapshot@50"), ("test-go", "test-go@50"), ("verify-tools", "verify-tools")):
            self.assertIn(f"would roll back {key} ({entry})", p.stdout)
        self.assertEqual(p.stdout.count("would roll back"), 3, "the 7 and the * are dropped, as read_jobs drops them")
        self.assertIn('one write, `variable delete SUPERCI_JOBS` (was ["mind-snapshot@50","test-go@50","verify-tools"])', p.stdout)
        self.assertIn("nothing written", p.stdout)
        self.assertFalse(os.path.exists(mark), "the App's token was never asked for")
        self.assert_nothing_written()

    def test_a_jobs_file_without_the_dry_mode_is_refused(self):
        f = self.jobs_file('["test-go@50"]')
        self.route(self.JOBS)
        p = self.canaryd("observe", "--jobs-file", f)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("--jobs-file needs --dry-run", p.stderr)
        self.assertFalse(os.path.exists(self.env["CANARY_STATE"]), "nothing ran")
        self.assertEqual(self.writes(), [])
        with open(self.env["JOBS"]) as fh:
            self.assertEqual(fh.read(), self.JOBS)

    def test_an_unreadable_or_malformed_jobs_file_exits_1_with_why_and_writes_nothing(self):
        capped = self.listener(capped=True, name="capped.json")
        for why, f in (("not JSON", self.jobs_file("test-go@50")), ("not an array", self.jobs_file('{"test-go": 50}')),
                       ("missing", os.path.join(self.tmp, "missing.json"))):
            p = self.canaryd("observe", "--dry-run", "--listener-state", capped, "--jobs-file", f)
            self.assertEqual(p.returncode, 1, f"{why}: {p.stdout}{p.stderr}")
            self.assertIn(f, p.stderr, why)
            self.assertNotIn("would roll back", p.stdout, why)
            self.assert_nothing_written()
        p = self.canaryd("observe", "--dry-run", "--listener-state", capped, "--jobs-file", self.jobs_file('{"test-go": 50}'))
        self.assertIn("is not a JSON array", p.stderr)
        p = self.canaryd("observe", "--dry-run", "--listener-state", capped, "--jobs-file", self.jobs_file("test-go@50"))
        self.assertIn("cannot read the jobs file", p.stderr)


class FailFast(Listener):
    """observe's fast rule, per key, per runner size and per run (a run failed when any of its legs in the window failed), over the last 15 minutes of
    the listener's own log: >=3 failed runs, >=25% of that size's completed runs, from >=3 sources (a PR, else a run), on >=3 machines, make the key's
    check due at once (the trigger); >=5 failed runs, >=80%, from >=3 sources, on >=3 machines, roll it back in that run (the emergency path)."""

    WF = "Authentic-Intelligence/megpt-mono/.github/workflows/lint-test-backend.yml@"

    def setUp(self):
        super().setUp()
        self.n = 0
        self.route('["test-go","unit-tests@50"]')

    def line(self, conclusion, ref, run, ago=60, name=None, workflow=None, ev="job.record", size="superci-4cpu", inst=None):
        self.n += 1
        t = time.time() - ago
        e = {"time": D.iso(t).replace("Z", ".000000001Z"), "level": "INFO", "msg": "tl", "v": 1, "ev": ev, "t": D.iso(t), "t_ms": int(t * 1000), "set": size,
             "run": run, "job": f"job-{self.n}", "name": name or f"unit-tests ({self.n % 8 + 1}/8)", "repo": "Authentic-Intelligence/megpt-mono",
             "workflow_ref": (workflow or self.WF) + ref, "event_name": "pull_request", "inst": inst or f"i-{self.n:04x}",  # a machine runs one job
             "result": {"success": "Succeeded", "failure": "Failed"}.get(conclusion, "Canceled"), "conclusion": conclusion, "partial": False}
        return json.dumps(e, separators=(",", ":"))  # as the listener writes it

    def run_of(self, ref, run, failed=1, ok=0, **kw):
        """The legs of one run: `failed` failed, `ok` succeeded."""
        return [self.line("failure", ref, run, **kw) for _ in range(failed)] + [self.line("success", ref, run, **kw) for _ in range(ok)]

    def log(self, *lines, mode="w"):
        with open(self.env["CANARY_LISTENER_LOG"], mode) as fh:
            fh.write("".join(line + "\n" for line in lines))

    def pr(self, n):
        return f"refs/pull/{n}/merge"

    def jobs(self):
        try:
            with open(self.env["JOBS"]) as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    def triggered(self):
        return (self.state()["keys"]["unit-tests"].get("failfast") or {})

    def trigger_notes(self):
        return [e for e in self.state()["recent"] if e["outcome"] == "failfast-trigger"]

    def broken(self):
        """5 of 6 runs failed, from 3 PRs: each failed run has one failed leg of 4, so only 5 of 24 legs failed (a rule of legs would see 21%)."""
        return [x for i in range(5) for x in self.run_of(self.pr(100 + i % 3), 5000 + i, 1, 3)] + self.run_of(self.pr(200), 6000, 0, 4)

    def test_five_of_six_runs_failing_from_three_sources_roll_the_key_back_by_the_ticks_own_writer(self):
        self.canaryd("observe")  # the keys are routed, the log is empty (and an old promotion of the key is due)
        s = self.state()
        s["promote"] = {"unit-tests": {"entry": "unit-tests@50", "at": "2026-11-28T04:00:00Z", "verdict": "KEEP [ramp: ready]"}}
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.assertEqual(self.jobs(), '["test-go","unit-tests@50"]')
        self.log(*self.broken())
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.jobs(), '["test-go"]', "only that key leaves SUPERCI_JOBS, as the tick's rollback takes it")
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("variable set SUPERCI_JOBS", self.writes()[0])
        self.assertEqual(self.gate_calls(), [], "no gate ran: the rule reads the listener's log and nothing else")
        s = self.state()
        k = s["keys"]["unit-tests"]
        self.assertEqual((k["listed"], k["last"]["outcome"], len(k["rollbacks"])), (False, "rollback", 1))
        line = k["rollbacks"][0]["line"]
        self.assertIn("failfast: 5 of 6 completed superci runs on superci-4cpu failed (83%)", line)
        self.assertIn("3 sources (PR #100, PR #101, PR #102) on 5 machines", line)
        self.assertEqual((k["rollbacks"][0]["before"], k["rollbacks"][0]["after"]), ('["test-go","unit-tests@50"]', '["test-go"]'))
        self.assertTrue(s["keys"]["test-go"]["listed"], "another key is left alone")
        self.assertEqual([(d["Value"], d["Dimensions"]) for d in self.metrics("CanaryRollback")], [(1, [{"Name": "Job", "Value": "unit-tests"}])])
        self.assertNotIn("unit-tests", s.get("promote") or {}, "a promotion the key earned is dropped with its routing")
        outcomes = [(e.get("key"), e["outcome"]) for e in s["recent"]]
        self.assertIn(("unit-tests", "failfast"), outcomes)
        self.assertIn(("unit-tests", "rollback"), outcomes)
        self.assertIn(("unit-tests", "promote-cancelled"), outcomes)
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.assertEqual(len(self.writes()), 1, "a second run finds it gone and writes nothing")

    def test_the_direct_rollback_of_one_co_routed_member_takes_every_member_in_one_write_and_leaves_other_keys(self):
        self.env["CANARY_COROUTE"] = os.path.join(self.tmp, "groups.json")
        self.write(self.env["CANARY_COROUTE"], json.dumps({"groups": [{"keys": ["unit-tests", "verify-tools"], "why": "a cache handoff"}]}))
        self.route('["test-go","unit-tests@50","verify-tools@50"]')
        self.canaryd("observe")
        self.log(*self.broken())
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.jobs(), '["test-go"]', "unit-tests and its partner verify-tools leave; test-go, in no group, stays")
        self.assertEqual(len(self.writes()), 1, self.writes())
        s = self.state()
        self.assertEqual({k: s["keys"][k]["listed"] for k in ("test-go", "unit-tests", "verify-tools")}, {"test-go": True, "unit-tests": False, "verify-tools": False})
        notes = [e for e in s["recent"] if e["outcome"] == "coroute-rollback"]
        self.assertEqual(len(notes), 1, [e["outcome"] for e in s["recent"]])
        self.assertEqual((notes[0]["key"], notes[0]["keys"]), ("unit-tests", ["verify-tools"]))
        self.assertIn("[unit-tests, verify-tools]", notes[0]["text"])

    def test_three_failed_runs_of_one_pr_trigger_nothing_and_three_sources_trigger_the_check_not_a_rollback(self):
        self.log(*[x for i in range(3) for x in self.run_of(self.pr(300), 7000 + i, 1, 1)], *[x for i in range(4) for x in self.run_of(self.pr(310 + i), 7200 + i, 0, 1)])
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.writes(), self.triggered(), self.trigger_notes()), ('["test-go","unit-tests@50"]', [], {}, []),
                         "3 failed runs of one PR, however often pushed: its own breakage, not superci's")
        self.log(*self.run_of(self.pr(301), 7100), *self.run_of(self.pr(302), 7101), mode="a")
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []), "5 of 9 runs is a trigger, not a rollback")
        ff = self.triggered()
        self.assertEqual((ff.get("set"), ff.get("failed"), ff.get("runs"), ff.get("sources"), ff.get("checked")),
                         ("superci-4cpu", 5, 9, ["PR #300", "PR #301", "PR #302"], None))
        notes = self.trigger_notes()
        self.assertEqual(len(notes), 1)
        self.assertIn("failfast-trigger: 5 of 9 completed superci runs on superci-4cpu failed (56%)", notes[0]["text"])
        self.assertEqual(self.gate_calls(), [], "observe runs no gate: the tick does")

    def test_a_size_that_breaks_alone_triggers_though_the_other_size_is_clean(self):
        main = "refs/heads/main"
        self.log(*[x for i in range(3) for x in self.run_of(main, 9600 + i, 1, 3, size="superci-4cpu")],  # every 4cpu run (of main) fails
                 *[x for i in range(10) for x in self.run_of(self.pr(620 + i), 9700 + i, 0, 2, size="superci-8cpu")])  # 8cpu clean: 3 of 13 runs overall
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        ff = self.triggered()
        self.assertEqual((ff.get("set"), ff.get("failed"), ff.get("runs"), ff.get("machines")), ("superci-4cpu", 3, 3, 3), "3 of 3 runs on 4cpu, judged apart from 8cpu")
        self.assertEqual(ff.get("sources"), ["main run 9600", "main run 9601", "main run 9602"])
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []), "3 runs are under the rollback's 5")

    def test_a_broken_main_across_many_prs_triggers_and_is_left_to_the_gate_under_80_percent(self):
        self.log(*[x for i in range(8) for x in self.run_of(self.pr(700 + i), 9800 + i, 1, 1)], *[x for i in range(4) for x in self.run_of(self.pr(720 + i), 9900 + i, 0, 2)])
        f = os.path.join(self.tmp, "jobs.json")
        self.write(f, '["test-go","unit-tests@50"]')
        p = self.canaryd("observe", "--dry-run", "--jobs-file", f)
        self.assertIn("would make the check of unit-tests (unit-tests@50) due at once: failfast-trigger: 8 of 12", p.stdout)
        self.assertIn("0 would be rolled back, 1 checked at once, nothing written", p.stdout)
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []), "8 of 12 runs (67%): the gate tells a broken main from superci's")
        self.assertEqual((self.triggered().get("failed"), self.triggered().get("runs"), len(self.triggered().get("sources"))), (8, 12, 8))
        self.log(*[x for i in range(8) for x in self.run_of(self.pr(730 + i), 9950 + i, 1, 0)], mode="a")
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]', "16 of 20 runs (80%) is the emergency path")

    def test_a_trigger_makes_the_key_due_first_on_the_next_tick_and_once_until_a_run_fails_after_its_check(self):
        self.canaryd("observe")
        self.canaryd("tick")  # both keys checked now (KEEP): neither is due for EVERY
        calls = len(self.gate_calls())
        self.assertEqual(sorted(self.gate_calls()), ["test-go", "unit-tests"])
        s = self.state()
        s["keys"]["test-go"]["last"]["at"] = "2026-11-28T04:00:00Z"  # test-go is due by its schedule, and has waited longest
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.log(*[x for i in range(3) for x in self.run_of(self.pr(1000 + i), 13000 + i, 1, 1)], *self.run_of(self.pr(1100), 13100, 0, 2))
        self.canaryd("observe")
        self.canaryd("observe")
        self.assertEqual(len(self.trigger_notes()), 1, "a key triggered is not triggered again before its check")
        self.canaryd("tick")
        self.assertEqual(self.gate_calls()[calls:], ["unit-tests", "test-go"], "the triggered key's gate runs before any other key's")
        self.assertIsNotNone(self.triggered()["checked"])
        self.assertEqual(self.state()["keys"]["unit-tests"]["last"]["outcome"], "keep")
        self.canaryd("observe")
        self.canaryd("tick")
        self.assertEqual((len(self.trigger_notes()), self.gate_calls()[calls + 2:]), (1, []), "the same failures, seen by that check, trigger nothing more")
        s = self.state()
        s["keys"]["unit-tests"]["failfast"]["checked"] = D.iso(time.time() - 10)  # the check began 10 s ago, after the failures (60 s ago)
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.log(*self.run_of(self.pr(1003), 13003, ago=0), mode="a")  # a run that failed after the check began
        self.canaryd("observe")
        self.assertEqual(len(self.trigger_notes()), 2, "a run failed since the check triggers it again")
        self.canaryd("tick")
        self.assertEqual(self.gate_calls()[calls + 2:], ["unit-tests"])

    def trigger_unit_tests(self):
        """unit-tests checked once, then three failed runs of three PRs trigger it (its check is due first); test-go waited longer, by its schedule."""
        self.canaryd("observe")
        self.canaryd("tick")
        s = self.state()
        s["keys"]["test-go"]["last"]["at"] = "2026-11-28T04:00:00Z"
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.log(*[x for i in range(3) for x in self.run_of(self.pr(1000 + i), 13000 + i, 1, 1)], *self.run_of(self.pr(1100), 13100, 0, 2))
        self.canaryd("observe")
        self.assertIsNone(self.triggered()["checked"])
        self.assertEqual(D.due(self.state(), time.time())[:2], ["unit-tests", "test-go"])

    def checked_with_no_result(self, **env):
        """The tick checks the triggered key and its check ends with no result (`env` makes it so); the trigger is unspent and the key still due first, and
        the next check that ends in a verdict spends it."""
        self.trigger_unit_tests()
        self.canaryd("tick", **env)
        k = self.state()["keys"]["unit-tests"]
        self.assertEqual((k["last"]["outcome"], k["inflight"], k["failfast"]["checked"]), ("nocheck", None, None), "the trigger is not spent")
        self.assertEqual(D.due(self.state(), time.time())[0], "unit-tests", "still due first")
        self.gate(KEEP)
        self.canaryd("tick")
        k = self.state()["keys"]["unit-tests"]
        self.assertEqual(k["last"]["outcome"], "keep")
        self.assertIsNotNone(k["failfast"]["checked"], "a verdict spends the trigger")
        self.assertNotIn("unit-tests", D.due(self.state(), time.time()))

    def test_a_check_that_ends_with_no_result_line_leaves_the_trigger_unspent_and_a_keep_spends_it(self):
        self.checked_with_no_result(SUPERCI_APP_TOKEN_CMD=TG.TOKEN_DOWN)  # canary.sh refuses and writes no result line

    def test_a_check_that_ends_with_a_nocheck_line_leaves_the_trigger_unspent_and_a_keep_spends_it(self):
        self.gate("raise SystemExit(2)\n")  # the gate refuses: canary.sh writes a nocheck line
        self.checked_with_no_result()

    def test_a_trigger_keeps_its_checks_start_to_the_millisecond_as_a_runs_end_is(self):
        self.canaryd("observe")
        self.canaryd("tick")
        self.log(*[x for i in range(3) for x in self.run_of(self.pr(1000 + i), 13000 + i, 1, 1)], *[x for i in range(5) for x in self.run_of(self.pr(1100 + i), 13100 + i, 0, 2)])
        self.canaryd("observe")
        self.canaryd("tick")
        self.assertRegex(self.triggered()["checked"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_a_run_that_ended_before_the_check_began_in_the_same_second_does_not_trigger_again_and_an_older_state_is_read(self):
        self.canaryd("observe")
        self.canaryd("tick")
        self.log(*[x for i in range(3) for x in self.run_of(self.pr(1000 + i), 13000 + i, 1, 1)], *[x for i in range(5) for x in self.run_of(self.pr(1100 + i), 13100 + i, 0, 2)])
        self.canaryd("observe")
        self.canaryd("tick")
        t0 = int(time.time()) - 10  # the check began at t0 + .91, and a failed run ended at t0 + .51, 0.4 s before it, in the same second
        s = self.state()
        s["keys"]["unit-tests"]["failfast"]["checked"] = getattr(D, "iso_ms", D.iso)(t0 + 0.91)  # as the tick keeps it
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.log(*self.run_of(self.pr(1003), 13003, ago=time.time() - (t0 + 0.51)), mode="a")
        self.canaryd("observe")
        self.assertEqual(len(self.trigger_notes()), 1, "a run that ended before the check began is not one that failed after it")
        s = self.state()
        s["keys"]["unit-tests"]["failfast"]["checked"] = D.iso(t0 + 0.91)  # a state from before the millisecond: its second is read as it was
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.log(*self.run_of(self.pr(1004), 13004, ago=0), mode="a")
        self.canaryd("observe")
        self.assertEqual(len(self.trigger_notes()), 2, "and a run that failed after it triggers again")

    def test_the_trigger_holds_at_a_quarter_of_the_runs_and_not_under(self):
        def runs(failed, ok):
            return [x for i in range(failed) for x in self.run_of(self.pr(1400 + i), 16000 + i, 1, 1)] + \
                   [x for i in range(ok) for x in self.run_of(self.pr(1500 + i), 16100 + i, 0, 2)]
        self.log(*runs(3, 10))
        self.canaryd("observe")
        self.assertEqual((self.triggered(), self.trigger_notes()), ({}, []), "3 of 13 runs is under 25%")
        self.log(*runs(3, 9))
        self.canaryd("observe")
        self.assertEqual((self.triggered().get("failed"), self.triggered().get("runs")), (3, 12), "3 of 12 runs is 25%")
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []))

    def test_a_hold_of_promotions_does_not_stop_a_fast_rollback_and_the_spend_cap_does(self):
        self.canaryd("observe")
        self.write(os.path.join(self.env["CANARY_STATE"], "hold-promotions"), "unit-tests broke 3 of 3 main runs\n")
        s = self.state()
        s["cap_inflight"] = {"at": D.iso(D.now()), "reason": "the listener's /state: spend.capped", "keys": ["unit-tests"], "before": '["unit-tests@50"]'}
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))  # the cap's rollback is marked and not yet written
        call = ("import sys; sys.path.insert(0, sys.argv[1]); import canaryd as D; "
                "print(D._fast_rollback('unit-tests', {'entry': 'unit-tests@50', 'fire': 'superci-4cpu', 'text': 't', 'sets': {'superci-4cpu': {'sources': {}}}}))")
        p = subprocess.run([sys.executable, "-B", "-c", call, os.path.join(self.root, "gate")], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual((p.stdout.strip(), p.returncode, self.writes()), ("False", 0, []), p.stderr)
        self.assertEqual(self.jobs(), '["test-go","unit-tests@50"]', "the spend cap's hold stops the rule's own write")
        s["cap_inflight"] = None
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.log(*self.broken())
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.jobs(), '["test-go"]', "with the hold of promotions alone, the key is rolled back")
        self.assertEqual(self.state()["keys"]["unit-tests"]["last"]["outcome"], "rollback")
        self.assertEqual(len(self.writes()), 1)

    def test_failed_runs_on_fewer_than_three_machines_trigger_nothing(self):
        self.log(*[x for i in range(6) for x in self.run_of(self.pr(1200 + i), 14000 + i, 1, 0, inst=f"i-bad{i % 2}")])  # two machines that each ran 3 jobs
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.triggered(), self.trigger_notes()), ('["test-go","unit-tests@50"]', {}, []), "6 of 6 runs, but on 2 machines")
        self.log(*self.run_of(self.pr(1210), 14010, inst="i-bad2"), mode="a")
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]', "a third machine")

    def test_four_failed_runs_trigger_and_the_fifth_rolls_back(self):
        self.log(*[x for i in range(4) for x in self.run_of(self.pr(400 + i), 8000 + i)])
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.writes(), self.triggered().get("failed")), ('["test-go","unit-tests@50"]', [], 4))
        self.log(*self.run_of(self.pr(404), 8004), mode="a")
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]')

    def test_under_80_percent_of_the_runs_failing_rolls_nothing_back(self):
        self.log(*[x for i in range(5) for x in self.run_of(self.pr(500 + i), 9000 + i)] + [x for i in range(2) for x in self.run_of(self.pr(600 + i), 9100 + i, 0, 1)])
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []), "5 of 7")
        self.log(*[x for i in range(3) for x in self.run_of(self.pr(505 + i), 9005 + i)], mode="a")
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]', "8 of 10 is 80%")

    def test_a_break_on_main_is_a_source_for_each_run_and_one_run_is_one_failed_run(self):
        self.log(*[self.line("failure", "refs/heads/main", 9500, name=f"unit-tests ({i}/8)") for i in range(1, 7)])  # six shards of ONE run of main
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.writes(), self.triggered()), ('["test-go","unit-tests@50"]', [], {}), "one run, however many legs")
        self.log(*[self.line("failure", "refs/heads/main", 9501 + i) for i in range(4)], mode="a")
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]', "5 failed runs of refs/heads/main")
        self.assertIn("main run 9500", self.state()["keys"]["unit-tests"]["rollbacks"][0]["line"])

    def test_a_merge_queues_branch_is_the_pr_it_names_and_a_pr_is_one_source_by_any_ref(self):
        q = "refs/heads/gh-readonly-queue/main/pr-710-0123456789abcdef0123456789abcdef01234567"
        self.log(*[self.line("failure", q, 12000 + i) for i in range(3)] + [self.line("failure", "refs/heads/trunk-merge/pr-711/4f1e", 12100 + i) for i in range(2)])
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.triggered()), ('["test-go","unit-tests@50"]', {}), "5 failed runs: PR 710 three times, PR 711 twice")
        self.log(self.line("failure", self.pr(710), 12200), mode="a")  # the same PR's own ref
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go","unit-tests@50"]', "still two sources")
        self.log(self.line("failure", "refs/heads/trunk-merge/pr-712-713/ab12", 12300), mode="a")  # a branch that names two PRs is one source
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]', "three sources")
        self.assertIn("3 sources (PR #710, PR #711, PR #712+713)", self.state()["keys"]["unit-tests"]["rollbacks"][0]["line"])

    def test_cancelled_and_skipped_legs_are_left_out_and_so_are_other_keys_and_old_records(self):
        self.log(*[self.line("failure", self.pr(800 + i), 10000 + i) for i in range(5)]
                 + [self.line("cancelled", self.pr(850), 10100 + i) for i in range(5)] + [self.line("skipped", self.pr(851), 10200)]
                 + [self.line("success", self.pr(852), 10300, workflow=self.WF.replace("lint-test-backend", "other"))]  # another workflow's job of the same name
                 + [self.line("success", self.pr(853), 10400, name="not-a-key")])
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]', "5 failures of the 5 completed runs of the key")
        self.log(*[self.line("failure", self.pr(900 + i), 11000 + i, ago=20 * 60) for i in range(8)])  # the failures are 20 minutes old
        self.route('["test-go","unit-tests@50"]', "2026-11-28T03:45:12Z")  # routed again
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go","unit-tests@50"]', "outside the last 15 minutes")

    def test_failures_before_the_keys_routing_are_not_its_failures(self):
        self.log(*[self.line("failure", self.pr(900 + i), 11000 + i, ago=600) for i in range(8)])
        self.route('["test-go","unit-tests@50"]', D.iso(time.time() - 120))  # listed two minutes ago: the failures are older than the write that routed it
        self.canaryd("observe")
        self.assertEqual((self.jobs(), self.writes(), self.triggered()), ('["test-go","unit-tests@50"]', [], {}))

    def test_the_whole_window_is_found_in_a_log_far_larger_than_one_read(self):
        old = [self.line("success", self.pr(1), 1, ago=3 * 3600, name=f"unit-tests ({i % 8 + 1}/8)") for i in range(9000)]  # about 3 MiB an hour old
        noise = [self.line("x", self.pr(1), 1, ev="hibernate") for _ in range(6000)]  # lines of other events, in the window
        legs = self.broken()
        self.log(*old, *legs[:12], *noise, *legs[12:])
        self.assertGreater(os.path.getsize(self.env["CANARY_LISTENER_LOG"]), 2 * 2**20)
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go"]')
        self.assertIn("5 of 6", self.state()["keys"]["unit-tests"]["rollbacks"][0]["line"])
        self.assertIs(self.state()["failfast_check"]["reached"], True)

    def test_a_read_the_size_cap_stops_short_of_the_window_is_kept_as_not_reached(self):
        self.log(*[self.line("x", self.pr(1), 1, ev="hibernate", ago=600) for _ in range(9000)], *self.broken())  # 3 MiB of the window, a cap of 1 MiB
        p = self.canaryd("observe", CANARY_FAILFAST_MAX_MB="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIs(self.state()["failfast_check"].get("reached"), False, "the read stopped at the cap, inside the window")
        self.log(*self.broken())
        self.canaryd("observe", CANARY_FAILFAST_MAX_MB="1")
        self.assertIs(self.state()["failfast_check"].get("reached"), True, "the whole log read")

    def test_the_fast_rollbacks_of_a_run_end_inside_the_units_time_limit(self):
        with open(os.path.join(HERE, "..", "..", "deploy", "superci-canary-observe.service")) as fh:
            limit = re.search(r"^TimeoutStartSec=(\d+)min$", fh.read(), re.M)
        self.assertIsNotNone(limit)
        self.assertLessEqual(D.FAST_BUDGET, 150)
        self.assertLess(D.FAST_BUDGET + D.FAST_WRITE_TIMEOUT, int(limit.group(1)) * 60 - 20, "the last rollback a run starts ends before systemd stops the run")

    def test_a_fast_rollback_that_raises_is_said_and_noted_and_observe_ends_well(self):
        self.canaryd("observe")
        self.write(os.path.join(self.env["CANARY_STATE"], "out"), "a file where the rollback's directory goes\n")
        self.log(*[self.line("failure", self.pr(1300 + i % 3), 15000 + i) for i in range(5)], self.line("success", self.pr(1310), 15100))
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the fast rollback of unit-tests failed: FileExistsError", p.stderr)
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []))
        k = self.state()["keys"]["unit-tests"]
        self.assertEqual((k["listed"], k["inflight"]), (True, None))
        self.assertIn(("unit-tests", "failfast-error"), [(e.get("key"), e["outcome"]) for e in self.state()["recent"]])

    def test_a_listed_key_keys_json_does_not_resolve_is_skipped_and_counted(self):
        self.route('["test-go","unit-tests@50","no-such-key"]')
        self.log(*self.broken())
        self.canaryd("observe")
        self.assertEqual(self.jobs(), '["test-go","no-such-key"]')
        c = self.state().get("failfast_check") or {}
        self.assertEqual((c.get("error"), c.get("judged"), c.get("skipped")), (None, 2, ["no-such-key"]))

    def dry_files(self):
        return {f: os.stat(os.path.join(self.env["CANARY_STATE"], f)).st_mtime_ns for f in os.listdir(self.env["CANARY_STATE"])} if os.path.exists(self.env["CANARY_STATE"]) else None

    def test_the_dry_mode_prints_the_rollback_and_writes_nothing(self):
        self.log(*self.broken())
        f = os.path.join(self.tmp, "jobs.json")
        self.write(f, '["test-go","unit-tests@50"]')
        p = self.canaryd("observe", "--dry-run", "--jobs-file", f)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("would roll back unit-tests (unit-tests@50): failfast: 5 of 6", p.stdout)
        self.assertNotIn("would roll back test-go", p.stdout)
        self.assertIn("judged 2 routed keys", p.stdout)
        self.assertIn("nothing written", p.stdout)
        self.assertFalse(os.path.exists(self.env["CANARY_STATE"]), "no state, no lock, no copy in S3")
        self.assertFalse(os.path.exists(self.env["AWSLOG"]), "no aws call: no S3 copy, no metric")
        self.assertEqual((self.writes(), self.metrics(), self.gate_calls(), os.path.getsize(self.env["GHLOG"])), ([], [], [], 0), "no gh call at all")
        self.assertEqual(self.jobs(), '["test-go","unit-tests@50"]')
        self.canaryd("observe")  # a real run, on the same log, rolls it back: the dry run left the state to it
        self.assertEqual(self.jobs(), '["test-go"]')
        before = self.dry_files()
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            body = fh.read()
        self.route('["test-go","unit-tests@50"]')
        p = self.canaryd("observe", "--dry-run", "--listener-log", self.env["CANARY_LISTENER_LOG"])
        self.assertIn("would roll back unit-tests", p.stdout, "the dry run reads SUPERCI_JOBS itself when it has no file")
        self.assertEqual(self.dry_files(), before)
        with open(os.path.join(self.env["CANARY_STATE"], "state.json")) as fh:
            self.assertEqual(fh.read(), body)
        self.assertEqual(len(self.writes()), 1)

    def test_an_unreadable_or_rotated_log_rolls_nothing_back_says_so_and_observe_does_the_rest(self):
        log = self.env["CANARY_LISTENER_LOG"]
        self.log(*self.broken())
        os.rename(log, log + ".1")  # rotated away: no file
        p = self.canaryd("observe")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.jobs(), self.writes()), ('["test-go","unit-tests@50"]', []))
        s = self.state()
        self.assertTrue(s["keys"]["unit-tests"]["listed"], "the sync of SUPERCI_JOBS was done")
        self.assertIn("FileNotFoundError", (s.get("failfast_check") or {}).get("error") or "")
        self.assertIn(("failfast-unreadable", None), [(e["outcome"], e.get("key")) for e in s["recent"]])
        self.assertIn("log unread", p.stderr)
        self.assertEqual(len(self.metrics("CanaryFailfastUnreadable")), 0, "the metric is sent with the outbox")
        self.canaryd("tick")
        self.assertEqual(len(self.metrics("CanaryFailfastUnreadable")), 1, "counted once the outbox is flushed (no second note for the same error)")
        os.mkdir(log)  # a path that cannot be read as a file
        self.route('["test-go","unit-tests@50","verify-tools"]')
        self.assertEqual(self.canaryd("observe").returncode, 0)
        s = self.state()
        self.assertTrue(s["keys"]["verify-tools"]["listed"], "a key routed meanwhile is synced")
        self.assertIn("IsADirectoryError", (s.get("failfast_check") or {}).get("error") or "")
        self.assertEqual(self.writes(), [])
        os.rmdir(log)
        self.log(self.line("failure", self.pr(1), 1))
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.assertEqual(self.state()["failfast_check"]["error"], None, "readable again")
        self.assertEqual(self.writes(), [])

    def test_the_log_shrinking_under_the_read_is_an_error_not_a_verdict(self):
        log = self.env["CANARY_LISTENER_LOG"]
        self.log(*self.broken())

        class Shrinking:  # a copytruncate between the seek to the end and the read
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return self.fh.__exit__(*a)

            def seek(self, *a):
                return self.fh.seek(*a)

            def read(self, n):
                self.fh.read(n)
                return b""

        with mock.patch.object(D, "open", lambda f, mode="r", *a, **k: Shrinking(open(f, mode)), create=True):
            with self.assertRaises(OSError):
                D.tail_records(log, time.time() - 900)
        self.assertEqual(len(D.tail_records(log, time.time() - 900)[0]), 24)

    def test_the_spend_cap_still_rolls_every_key_back_when_the_log_is_unreadable(self):
        os.remove(self.env["CANARY_LISTENER_LOG"])
        self.listener(capped=True)
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.assertIsNone(self.jobs(), "SUPERCI_JOBS deleted by the cap's rollback")
        self.assertEqual([k for k, v in self.state()["keys"].items() if not v["listed"]], ["test-go", "unit-tests"])
        self.assertEqual(len(self.metrics("CanaryRollback")), 2)


# ready.py as canaryd runs it: logs its argv, writes its --json with a cost line, prints a verdict and exits with READY_EXIT (0 READY, 1 NOT READY,
# else a crash with no verdict).
READY_FAKE = r"""import json, os, sys
open(os.environ["READY_CALLS"], "a").write(json.dumps(sys.argv[1:]) + "\n")
code = int(os.environ.get("READY_EXIT", "1"))
if code in (0, 1):
    json.dump({"cost": "superci $90.00 / 100 jobs = $0.9000/job vs Blacksmith $1.20 = $0.0120/job (75.00x)"}, open(sys.argv[sys.argv.index("--json") + 1], "w"))
    print("PASS  e2e median  key test-go")
    print("READY" if code == 0 else "NOT READY (capped rollback plane)")
else:
    print("Traceback: boom")
sys.exit(code)
"""


class Ready(Listener):
    def setUp(self):
        super().setUp()
        self.write(os.path.join(self.root, "gate", "ready.py"), READY_FAKE)
        self.env["READY_CALLS"] = os.path.join(self.tmp, "ready-calls")

    def calls(self):
        with open(self.env["READY_CALLS"]) as fh:
            return [json.loads(line) for line in fh]

    def windows(self, argv):
        return [argv[i + 1] for i, x in enumerate(argv) if x == "--window"]

    def test_a_key_that_left_superci_jobs_is_judged_on_its_routed_window(self):
        self.route('["test-go","mind-snapshot@50"]', "2026-11-28T23:21:47Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.route('["test-go"]', "2026-11-29T02:00:00Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        until = self.state()["keys"]["mind-snapshot"]["until"]
        self.assertIsNotNone(until, "leaving SUPERCI_JOBS ends its window")
        p = self.canaryd("ready")
        self.assertEqual(p.returncode, 0, p.stderr)
        argv = self.calls()[-1]
        self.assertEqual(argv[argv.index("--keys") + 1], "mind-snapshot@50,test-go")
        self.assertEqual(self.windows(argv), [f"mind-snapshot@50=2026-11-28T23:21:47Z..{until}", "test-go=2026-11-28T23:21:47Z"], "a listed key runs to now")
        self.assertEqual(argv[argv.index("--canary-state") + 1], os.path.join(self.env["CANARY_STATE"], "state.json"))
        self.assertEqual(argv[argv.index("--window-hours") + 1], "24", "the canary's window, so ready.py reads what the ticks cached")
        self.assertEqual(argv[argv.index("--cache") + 1], os.path.join(self.env["CANARY_STATE"], "gate-cache"), "canaryd's GATE_CACHE")
        r = self.state()["ready"]
        self.assertEqual((r["exit"], r["verdict"]), (1, "NOT READY (capped rollback plane)"))
        self.assertEqual(r.get("cost"), "superci $90.00 / 100 jobs = $0.9000/job vs Blacksmith $1.20 = $0.0120/job (75.00x)", "the cost line is kept in the hourly row")
        self.assertEqual([d["Value"] for d in self.metrics("ReadyVerdict")], [0])
        st = self.canaryd("status").stdout
        self.assertIn("readiness: NOT READY (capped rollback plane)", st)
        self.assertIn("  cost (report-only): superci $90.00 / 100 jobs = $0.9000/job", st)

    def test_ready_keys_name_the_keys_and_the_operators_since_gives_a_window_with_its_end(self):
        self.assertEqual(self.canaryd("since", "verify-tools@50", "2026-11-28T23:21:47Z", "2026-11-29T02:53:22Z").returncode, 0)
        p = self.canaryd("ready", CANARY_READY_KEYS="verify-tools@50,unit-tests@50", READY_EXIT="0")
        self.assertEqual(p.returncode, 0, p.stderr)
        argv = self.calls()[-1]
        self.assertEqual(argv[argv.index("--keys") + 1], "verify-tools@50,unit-tests@50")
        self.assertEqual(self.windows(argv), ["verify-tools@50=2026-11-28T23:21:47Z..2026-11-29T02:53:22Z"], "a key the state does not know has no window")
        self.assertEqual(self.state()["ready"]["verdict"], "READY")
        self.assertEqual([d["Value"] for d in self.metrics("ReadyVerdict")], [1])
        self.assertNotEqual(self.canaryd("since", "verify-tools", "2026-11-29T02:53:22Z", "2026-11-28T23:21:47Z").returncode, 0, "UNTIL before SINCE")

    def test_a_key_that_left_before_its_end_was_kept_is_judged_only_when_named_up_to_its_last_outcome(self):
        self.route('["test-go","mind-snapshot@50"]', "2026-11-28T23:21:47Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        f = os.path.join(self.env["CANARY_STATE"], "state.json")
        with open(f) as fh:
            st = json.load(fh)
        k = st["keys"]["mind-snapshot"]  # as a release before `until` existed left a key that was dropped from SUPERCI_JOBS
        k["listed"], k["until"], k["last"] = False, None, {"at": "2026-11-29T01:00:00Z", "outcome": "unlisted", "text": ""}
        with open(f, "w") as fh:
            json.dump(st, fh)
        self.assertEqual(self.canaryd("ready").returncode, 0)
        argv = self.calls()[-1]
        self.assertEqual(argv[argv.index("--keys") + 1], "test-go", "an unknown end is not a window that runs to now")
        self.assertEqual(self.canaryd("ready", CANARY_READY_KEYS="mind-snapshot@50").returncode, 0)
        self.assertEqual(self.windows(self.calls()[-1]), ["mind-snapshot@50=2026-11-28T23:21:47Z..2026-11-29T01:00:00Z"], "named, it ends at its last outcome")

    def test_a_run_with_no_verdict_is_kept_as_such_and_publishes_nothing(self):
        self.canaryd("since", "test-go", "2026-11-28T23:21:47Z")
        p = self.canaryd("ready", READY_EXIT="2")
        self.assertEqual(p.returncode, 1)
        r = self.state()["ready"]
        self.assertIsNone(r["exit"])
        self.assertIn("exited 2 with no verdict", r["verdict"])
        self.assertEqual(self.metrics("ReadyVerdict"), [])

    def test_a_key_the_spend_cap_sent_back_is_judged_on_its_window_up_to_the_cap(self):
        self.route('["test-go"]', "2026-11-28T23:21:47Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        p = self.canaryd("observe", CANARY_LISTENER_STATE=self.listener(capped=True))
        self.assertEqual(p.returncode, 0, p.stderr)
        k = self.state()["keys"]["test-go"]
        self.assertEqual((k["listed"], k["last"]["outcome"]), (False, "rollback"))
        self.assertIsNotNone(k["until"], "the cap's rollback ends the key's routed window, as every other way out of SUPERCI_JOBS does")
        self.assertEqual(self.canaryd("ready").returncode, 0)
        self.assertEqual(self.windows(self.calls()[-1]), [f"test-go=2026-11-28T23:21:47Z..{k['until']}"])

    def test_each_run_first_proves_the_capped_rollback_with_a_dry_run_and_writes_nothing(self):
        self.route('["test-go","unit-tests@50"]', "2026-11-28T23:21:47Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        p = self.canaryd("ready")
        self.assertEqual(p.returncode, 0, p.stderr)
        proof = self.state().get("cap_proof")
        self.assertIsNotNone(proof, "each ready run records a capped dry run")
        self.assertTrue(proof["ok"], proof)
        self.assertEqual(proof["keys"], ["test-go", "unit-tests"])
        self.assertIn("would roll back test-go", proof["text"])
        self.assertIn("spend.capped", proof["text"])
        self.assertTrue(os.path.exists(self.env["JOBS"]), "a dry run: SUPERCI_JOBS is untouched")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.metrics("CanaryRollback"), [])
        with open(os.path.join(self.env["CANARY_STATE"], "cap-proof-state.json")) as fh:
            self.assertIs(json.load(fh)["spend"]["capped"], True, "the copy the dry run read is capped; the listener's own /state is not")
        self.assertIn("capped rollback dry run: passed", self.canaryd("status").stdout)

    def test_a_listener_state_it_cannot_read_is_a_failed_proof(self):
        self.route('["test-go"]', "2026-11-28T23:21:47Z")
        self.assertEqual(self.canaryd("observe").returncode, 0)
        self.assertEqual(self.canaryd("ready", CANARY_LISTENER_STATE=os.path.join(self.tmp, "no-such-state.json")).returncode, 0)
        proof = self.state().get("cap_proof")
        self.assertIsNotNone(proof, "a proof that could not run is recorded as failed")
        self.assertFalse(proof["ok"])
        self.assertIn("the listener's /state is unreadable", proof["text"])
        self.assertIn("capped rollback dry run: FAILED", self.canaryd("status").stdout)

    def test_no_key_runs_nothing(self):
        p = self.canaryd("ready")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no key to judge", self.state()["ready"]["verdict"])
        self.assertFalse(os.path.exists(self.env["READY_CALLS"]))


class Units(unittest.TestCase):
    """The units canary-install.sh installs: what they run, as whom, how often."""

    def unit(self, name):
        c = configparser.ConfigParser(strict=False, interpolation=None)
        c.optionxform = str
        c.read(os.path.join(DEPLOY, name))
        return c

    def env(self, name):
        """Every Environment= line of a unit (systemd adds them up; configparser would keep only the last)."""
        out = {}
        with open(os.path.join(DEPLOY, name)) as fh:
            for line in fh:
                if line.startswith("Environment="):
                    for kv in line[len("Environment="):].split():
                        k, _, v = kv.partition("=")
                        out[k] = v
        return out

    def test_the_tick_runs_a_minute_after_the_last_ended_and_once_soon_after_install(self):
        t = self.unit("superci-canary.timer")["Timer"]
        self.assertEqual(t["OnUnitInactiveSec"], "60s", "a minute after the last tick ended: a long check never stacks a second tick")
        self.assertIn("OnActiveSec", t, "a timer just enabled has no last run to count from")
        self.assertIn("OnBootSec", t)
        o = self.unit("superci-canary-observe.timer")["Timer"]
        self.assertEqual(o["OnUnitActiveSec"], "60s")

    def test_the_services_run_canaryd_on_the_listener_token_and_the_instance_role(self):
        for name, cmd in (("superci-canary.service", "tick"), ("superci-canary-observe.service", "observe")):
            s = self.unit(name)
            self.assertEqual(s["Service"]["Type"], "oneshot")
            self.assertEqual(s["Service"]["ExecStart"].split()[-1], cmd)
            self.assertIn("/opt/superci-canary/tools/gate/canaryd.py", s["Service"]["ExecStart"])
            self.assertEqual(s["Service"]["StateDirectory"], "superci-canary")
            self.assertEqual(s["Service"]["User"], "superci-canary")
            env = self.env(name)
            self.assertEqual(env["SUPERCI_TOKEN_LOCAL"], "1", "the token is asked of the listener's own endpoint")
            self.assertEqual(env["AWS_CONFIG_FILE"], "/opt/superci-canary/aws-config")
            self.assertEqual(env["CANARY_STATE_S3"], "s3://superci-pull-243891825325/canary-state/state.json")
            self.assertGreaterEqual(int(env["EVERY"]), 600)
            self.assertTrue(env["PATH"].startswith("/opt/superci-canary/bin:"), "canary.sh's python3 is the one the install links")
            for secret in ("GH_TOKEN", "GITHUB_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "ON_ROLLBACK"):
                self.assertNotIn(secret, env)

    def test_the_probe_runs_as_the_tick_does(self):
        tick, probe = self.unit("superci-canary.service")["Service"], self.unit("superci-canary-probe.service")["Service"]
        self.assertEqual(probe["Type"], "oneshot")
        self.assertEqual(probe["ExecStart"], tick["ExecStart"].rsplit(" ", 1)[0] + " probe")
        for k in ("User", "DynamicUser", "StateDirectory"):
            self.assertEqual(probe[k], tick[k], k)
        self.assertEqual(self.env("superci-canary-probe.service"), self.env("superci-canary.service"), "the same environment, so it fails when a tick would")
        self.assertNotIn("Install", self.unit("superci-canary-probe.service"), "started by health alone, never by a timer or at boot")

    def test_the_readiness_check_runs_hourly_as_the_tick_does_and_never_inside_it(self):
        t = self.unit("superci-canary-ready.timer")["Timer"]
        self.assertEqual(t["OnUnitInactiveSec"], "1h", "an hour after the last one ended: a long run never stacks a second")
        self.assertIn("OnBootSec", t)
        r, tick = self.unit("superci-canary-ready.service")["Service"], self.unit("superci-canary.service")["Service"]
        self.assertEqual(r["Type"], "oneshot")
        self.assertEqual(r["ExecStart"], tick["ExecStart"].rsplit(" ", 1)[0] + " ready")
        for k in ("User", "DynamicUser", "StateDirectory"):
            self.assertEqual(r[k], tick[k], k)
        env = self.env("superci-canary-ready.service")
        self.assertEqual({k: v for k, v in env.items() if k != "CANARY_READY_KEYS"}, self.env("superci-canary.service"))
        with open(os.path.join(DEPLOY, "canary-install.sh")) as fh:
            self.assertIn("systemctl enable --now superci-canary-ready.timer", fh.read())

    def test_the_aws_profile_has_no_keys_so_the_instance_role_answers(self):
        c = configparser.ConfigParser()
        c.read(os.path.join(DEPLOY, "canary-aws-config"))
        self.assertEqual(dict(c["profile ci-runners"]), {"region": "us-east-1"})


READY = "print('canary @JOB@: KEEP   [ramp: ready]')\n"
ARGS = "import os, sys\nopen(os.environ['GATE_CALLS'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\nprint('canary: KEEP')\n"


class OwnWorkflow(Listener):
    """At about 120 keys from about 50 workflows, each key is judged against the runs of its own workflow and job (keys.json, keymap.py)."""

    def calls(self):
        with open(self.env["GATE_CALLS"]) as fh:
            return fh.read().splitlines()

    def test_two_keys_of_two_workflows_are_each_judged_against_their_own_workflow_and_job(self):
        self.route('["unit-tests@50","aura-code-ci/gates@50"]')
        self.canaryd("observe")
        self.write(os.path.join(self.root, "gate", "gate.py"), ARGS)
        self.canaryd("tick")
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        ut = next(c for c in calls if "--split 50" in c and "unit-tests" in c)
        ac = next(c for c in calls if c is not ut)
        self.assertIn("job unit-tests --workflow lint-test-backend.yml --job-name unit-tests", ut)
        self.assertIn("job gates --workflow aura-code-ci.yml --job-name types + lint + format + test + build", ac,
                      "a qualified key is its workflow's job id, its legs named as GitHub names them")
        self.assertIn("--min-remaining 1500", ac, "the gate stops reading at the floor too")
        tick = self.state()["ticked"]["at"]
        self.assertIn(f"--share-tick {int(D.epoch(tick))}", ac, "the checks of one tick share their GitHub reads")

    def test_a_key_the_map_does_not_resolve_is_not_judged_and_says_why(self):
        self.route('["aurarn-patch-preview/result@50","no-such-job@50"]')
        self.canaryd("observe")
        self.canaryd("tick")
        self.assertEqual(self.gate_calls(), [], "neither key is checked against a workflow that is not its own")
        k = self.state()["keys"]
        self.assertEqual((k["aurarn-patch-preview/result"]["last"]["outcome"], k["aurarn-patch-preview/result"]["nocheck"]), ("nocheck", 1))
        self.assertIn("aurarn-patch-preview.yml:result is named by an expression alone", k["aurarn-patch-preview/result"]["last"]["text"])
        self.assertIn("no-such-job is not in keys.json", k["no-such-job"]["last"]["text"])
        self.assertEqual({d["Dimensions"][0]["Value"]: d["Value"] for d in self.metrics("CanaryNoCheckTicks")}, {"aurarn-patch-preview/result": 1, "no-such-job": 1},
                         "a key never judged pages as any key with no check does")
        self.assertNotIn("promote", self.state(), "and nothing promotes it")

    def test_a_key_whose_legs_are_in_several_workflows_is_judged_over_all_of_them(self):
        legs = [{"workflow": "own.yml", "name": "gate"}, {"workflow": "a.yml", "name": "x / gate"}, {"workflow": "b.yml", "name": "y (all) / gate"}]
        self.write(os.path.join(self.root, "gate", "keys.json"), json.dumps({"megpt": "abc", "keys": {"two-callers": {
            "workflow": "own.yml", "job": "gate", "name": "gate", "sizes": [4], "legs": legs, "bare": "gate", "via": "lib.yml, on its own (workflow_dispatch) and called by a.yml:x, b.yml:y"}}}))
        self.route('["two-callers@50"]')
        self.canaryd("observe")
        self.write(os.path.join(self.root, "gate", "gate.py"), ARGS)
        self.canaryd("tick")
        (call,) = self.calls()
        self.assertIn("job gate --workflow own.yml --job-name gate", call)
        self.assertIn("--also-leg a.yml=x / gate", call, call)
        self.assertIn("--also-leg b.yml=y (all) / gate", call, call)
        self.assertEqual(call.count("--also-leg"), 2, call)
        self.assertIn("--bare-name gate", call, "the job's name in its own workflow, which a record of it in a caller's run carries")
        said = self.canaryd("status").stdout
        self.assertIn("judged as job gate over 3 workflows", said)

    def test_the_checks_of_a_tick_go_workflow_by_workflow(self):
        self.route('["unit-tests@50","aura-code-ci/gates@50","mind-snapshot@50","docker@50"]')
        self.canaryd("observe")
        self.write(os.path.join(self.root, "gate", "gate.py"), ARGS)
        self.canaryd("tick")
        wfs = [c.split("--workflow ")[1].split()[0] for c in self.calls()]
        self.assertEqual(sorted(set(wfs)), ["aura-code-ci.yml", "lint-test-backend.yml"], wfs)
        self.assertEqual(wfs, [wfs[0]] * 2 + [wfs[2]] * 2, "the two keys of each workflow one after the other")


class Promote(Listener):
    """A split whose check says KEEP with the gate's ramp rule met goes to the whole job, in one write per tick."""

    def tick_alone(self, **extra):
        """A tick in a process group of its own, as the timer starts it: a crash (kill -9 0 in a gh it runs) takes canaryd and nothing else."""
        return subprocess.run([sys.executable, "-B", os.path.join(self.root, "gate", "canaryd.py"), "tick"], env=dict(self.env, **extra),
                              capture_output=True, text=True, timeout=120, start_new_session=True)

    def jobs(self):
        with open(self.env["JOBS"]) as fh:
            return json.load(fh)

    def test_a_ramp_ready_keep_at_50_promotes_the_key_once_and_it_is_still_checked(self):
        self.route('["test-go","unit-tests@50"]')
        self.canaryd("observe")
        self.gate(KEEP)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["test-go", "unit-tests@50"], []), "a KEEP short of the ramp rule keeps the split")
        self.age("unit-tests", 600)
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["test-go", "unit-tests"])
        self.assertEqual(len(self.writes()), 1, self.writes())
        k = self.state()["keys"]["unit-tests"]
        self.assertEqual([(p["entry"], p["after"]) for p in k["promotions"]], [("unit-tests@50", ["test-go", "unit-tests"])])
        self.assertEqual([d["Dimensions"][0]["Value"] for d in self.metrics("CanaryPromote")], ["unit-tests"])
        self.canaryd("observe")
        self.canaryd("tick")
        self.assertEqual(self.gate_calls()[-1], "unit-tests", "the key at 100% is checked again at once")
        self.assertEqual(len(self.writes()), 1, "and never promoted twice")
        self.assertEqual(len(self.state()["keys"]["unit-tests"]["promotions"]), 1, "its promotion survives observe's new routing")
        self.gate(HARM)
        self.age("unit-tests", 600)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["test-go"], "a promoted key still rolls back")

    def test_a_crash_between_the_write_and_its_record_promotes_once(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        died = self.tick_alone(CRASH_ON_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.assertEqual(self.jobs(), ["unit-tests"], "the write landed")
        self.assertIn("unit-tests", self.state().get("promote") or {}, "and its record did not")
        self.assertEqual(self.tick_alone().returncode, 0)
        self.assertEqual(self.tick_alone().returncode, 0)
        self.assertEqual(len(self.writes()), 1, "the next tick's fresh read finds the key plain and writes nothing")
        self.assertEqual(len(self.state()["keys"]["unit-tests"]["promotions"]), 1)
        self.assertEqual(len(self.metrics("CanaryPromote")), 1)
        self.assertEqual(self.state().get("promote"), {})

    def test_three_promotions_in_one_tick_are_one_write(self):
        self.route('["test-go@50","unit-tests@50","mind-snapshot@50","verify-tools"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["test-go", "unit-tests", "mind-snapshot", "verify-tools"])
        self.assertEqual(len(self.writes()), 1, self.writes())
        self.assertEqual(sorted(d["Dimensions"][0]["Value"] for d in self.metrics("CanaryPromote")), ["mind-snapshot", "test-go", "unit-tests"])

    def test_a_key_rolled_back_before_its_promotion_is_written_is_not_promoted(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        died = self.tick_alone(CRASH_BEFORE_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.route('["test-go"]', "2026-11-28T05:00:00Z")  # taken out by hand (or rolled back) before the next tick
        self.tick_alone()
        self.assertEqual(self.jobs(), ["test-go"], "a promotion never puts back a key that left")
        self.assertEqual(self.metrics("CanaryPromote"), [])
        self.assertIn("promote-dropped", [r["outcome"] for r in self.state()["recent"]])


    def test_a_promotion_never_undoes_the_spend_caps_rollback(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        s = self.state()
        s["cap_inflight"] = {"at": D.iso(D.now()), "reason": "the listener's /state: spend.capped", "keys": ["unit-tests"], "before": '["unit-tests@50"]'}
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))  # observe marked its rollback and has yet to write it
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []), "no promotion is written while the cap's rollback is in flight")
        self.assertIn("unit-tests", self.state().get("promote") or {}, "it stays due")

    def hold(self, reason="unit-tests broke 3 of 3 main runs"):
        """The operator's hold: STATE_DIR/hold-promotions, its first line the reason."""
        os.makedirs(self.env["CANARY_STATE"], exist_ok=True)
        self.write(os.path.join(self.env["CANARY_STATE"], "hold-promotions"), reason + "\nsecond line\n")

    def release(self):
        os.remove(os.path.join(self.env["CANARY_STATE"], "hold-promotions"))

    def test_a_hold_file_keeps_a_ramp_ready_keep_from_promoting_and_the_promotion_stays_due(self):
        self.route('["test-go","unit-tests@50"]')
        self.canaryd("observe")
        self.hold()
        self.gate(READY)
        p = self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["test-go", "unit-tests@50"], []), "SUPERCI_JOBS is unchanged and nothing is written")
        self.assertEqual(self.metrics("CanaryPromote"), [])
        self.assertIn("unit-tests", self.state().get("promote") or {}, "the promotion is due")
        self.assertIn("unit-tests broke 3 of 3 main runs", p.stderr, "and the tick says why it waits")
        self.assertNotIn("second line", p.stderr, "the first line is the reason")
        self.assertIn("unit-tests", self.gate_calls(), "the key is still checked")

    def test_a_rollback_goes_on_under_a_hold_and_its_neighbour_is_not_promoted(self):
        self.route('["test-go@50","unit-tests@50"]')
        self.canaryd("observe")
        self.hold()
        self.gate("if job == 'test-go':\n    print('canary test-go@50: FAIL wall p90 1.9x')\n    raise SystemExit(3)\nprint('canary ' + job + ': KEEP   [ramp: ready]')\n")
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["unit-tests@50"], "test-go is rolled back, and unit-tests is not promoted")
        self.assertEqual(len(self.state()["keys"]["test-go"]["rollbacks"]), 1)
        self.assertEqual(len(self.writes()), 1, "the rollback is the one write")

    def test_removing_the_hold_lets_the_due_promotion_through_once(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.hold()
        self.gate(READY)
        self.canaryd("tick")
        self.age("unit-tests", 600)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []), "held across ticks")
        self.release()
        self.canaryd("tick")  # the key is not due for a check: the promotion an earlier tick left due is what goes in
        self.assertEqual(self.jobs(), ["unit-tests"], "the first tick after the file is gone writes it")
        self.assertEqual(len(self.writes()), 1, self.writes())
        self.assertEqual(self.state().get("promote"), {})
        self.assertEqual(len(self.metrics("CanaryPromote")), 1)

    def test_a_promotion_a_hold_left_due_is_not_written_once_the_latest_check_is_no_longer_ready(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.hold()
        self.gate(READY)
        self.canaryd("tick")
        self.assertIn("unit-tests", self.state().get("promote") or {})
        self.gate(KEEP)  # the next check: a KEEP short of the ramp rule
        self.age("unit-tests", 600)
        self.canaryd("tick")
        self.release()
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []), "the verdict is no longer current")
        self.assertEqual(self.state().get("promote"), {})
        self.assertIn("promote-cancelled", [r["outcome"] for r in self.state()["recent"]])

    def test_status_prints_the_hold_and_its_reason_and_nothing_without_one(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.assertNotIn("HELD", self.canaryd("status").stdout)
        self.hold()
        p = self.canaryd("status")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("promotions HELD:", p.stdout)
        self.assertIn("unit-tests broke 3 of 3 main runs", p.stdout)
        self.release()
        self.assertNotIn("HELD", self.canaryd("status").stdout)

    def test_a_promotion_a_hold_left_due_is_not_written_after_a_check_whose_rollback_failed(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.hold()
        self.gate(READY)
        self.canaryd("tick")
        self.assertIn("unit-tests", self.state().get("promote") or {})
        self.gate("print('canary ' + job + '@50: FAIL wall p90 1.9x')\nraise SystemExit(3)\n")
        self.age("unit-tests", 600)
        self.canaryd("tick", GH_LEAK_ON_WRITE="1")  # GitHub refuses the rollback's write: the key stays at @50
        self.assertEqual(self.state()["keys"]["unit-tests"]["last"]["outcome"], "rollback-failed")
        self.release()
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.metrics("CanaryPromote")), (["unit-tests@50"], []), "a key whose latest verdict is ROLL BACK is not promoted")
        self.assertIn("promote-cancelled", [r["outcome"] for r in self.state()["recent"]])

    def test_a_dangling_link_named_hold_promotions_holds(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        os.symlink("/nonexistent-hold-target", os.path.join(self.env["CANARY_STATE"], "hold-promotions"))
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []))
        self.assertIn("HELD", self.canaryd("status").stdout)

    def test_a_landed_unrecorded_promotion_under_a_hold_is_still_recorded(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        died = self.tick_alone(CRASH_ON_WRITE=os.path.join(self.tmp, "crashed"))
        self.assertEqual(died.returncode, -9, died.stderr)
        self.assertEqual(self.jobs(), ["unit-tests"])
        self.canaryd("observe")  # the minute timer sees the key plain
        self.hold()
        self.tick_alone()
        self.release()
        self.tick_alone()
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(len(self.state()["keys"]["unit-tests"].get("promotions", [])), 1, [r for r in self.state()["recent"] if "promot" in r["outcome"]])
        self.assertEqual(len(self.metrics("CanaryPromote")), 1)

    def test_a_non_utf8_hold_file_still_lets_a_rollback_through(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        with open(os.path.join(self.env["CANARY_STATE"], "hold-promotions"), "wb") as fh:
            fh.write(b"\xff\xfe caf\xe9 broke\n")
        self.gate(HARM)
        p = self.canaryd("tick")
        self.assertEqual(len(self.state()["keys"]["unit-tests"]["rollbacks"]), 1, p.stderr[-800:])
        self.assertEqual(self.canaryd("status").returncode, 0)

    def test_a_non_utf8_hold_file_with_a_due_promotion_still_lets_a_rollback_through(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        with open(os.path.join(self.env["CANARY_STATE"], "hold-promotions"), "wb") as fh:
            fh.write(b"\xff\xfe caf\xe9 broke\n")
        self.gate(READY)
        p1 = self.canaryd("tick")
        self.gate(HARM)
        self.age("unit-tests", 600)
        p2 = self.canaryd("tick")
        self.assertEqual(len(self.state()["keys"]["unit-tests"]["rollbacks"]), 1, (p1.returncode, p2.returncode, p2.stderr[-600:]))

    def test_the_reason_is_one_bounded_line_without_control_characters(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.hold("why \x1b[2J\x07 " + "y" * 5000)
        held = [line for line in self.canaryd("status").stdout.splitlines() if "HELD" in line]
        self.assertEqual(len(held), 1)
        self.assertNotIn("\x1b", held[0])
        self.assertNotIn("\x07", held[0])
        self.assertLess(len(held[0]), 600)

    def wait_for(self, what, done, p, limit=60):
        """Polls until done() is true; fails with the tick's output when the tick ends first or limit seconds pass."""
        end = time.monotonic() + limit
        while not done():
            if p.poll() is not None or time.monotonic() > end:
                self.fail(f"{what} never came (tick exit {p.poll()}): {p.stderr.read() if p.poll() is not None else ''}")
            time.sleep(0.05)

    def test_a_promotion_is_written_when_its_workflows_checks_end_even_if_a_later_check_hangs_and_the_tick_is_killed(self):
        self.route('["unit-tests@50","aura-code-ci/gates@50"]')  # lint-test-backend.yml and aura-code-ci.yml: aura-code-ci's goes first
        self.canaryd("observe")
        pgid = os.path.join(self.tmp, "hung-check-pgid")
        self.gate(f"import time\nif job == 'unit-tests':\n    open({pgid!r}, 'w').write(str(os.getpgid(0)))\n    time.sleep(600)\n"
                  + READY)
        p = subprocess.Popen([sys.executable, "-B", os.path.join(self.root, "gate", "canaryd.py"), "tick"], env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, 9))
        self.wait_for("the second workflow's check", lambda: os.path.exists(pgid) and os.path.getsize(pgid), p)
        # systemd's TimeoutStartSec stops the unit: its whole cgroup, the tick and the hung check's group, is killed
        os.killpg(p.pid, 9)
        with open(pgid) as fh:
            os.killpg(int(fh.read()), 9)
        p.communicate()
        self.assertEqual(self.jobs(), ["unit-tests@50", "aura-code-ci/gates"],
                         "the promotion was written once aura-code-ci.yml's checks ended, before the hung check of the next workflow")
        s = self.state()
        self.assertEqual([pr["entry"] for pr in s["keys"]["aura-code-ci/gates"]["promotions"]], ["aura-code-ci/gates@50"], "and recorded")
        self.assertEqual([d["Dimensions"][0]["Value"] for d in s["outbox"] if d["MetricName"] == "CanaryPromote"], ["aura-code-ci/gates"])
        self.assertEqual(s.get("promote"), {})
        self.assertIsNotNone(s["keys"]["unit-tests"]["inflight"], "the tick died inside the later check")
        self.assertEqual(len(self.writes()), 1, self.writes())

    def test_observe_does_not_wait_on_a_slow_promotion(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        p = subprocess.Popen([sys.executable, "-B", os.path.join(self.root, "gate", "canaryd.py"), "tick"],
                             env=dict(self.env, HANG_ON_WRITE="1", HANG_SECONDS="30"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, 9))
        self.wait_for("the promotion's write", lambda: bool(self.writes()), p)
        t = time.monotonic()
        o = self.canaryd("observe")
        took = time.monotonic() - t
        self.assertEqual(o.returncode, 0, o.stderr)
        self.assertIsNone(p.poll(), "the promotion's write is still in flight")
        self.assertLess(took, 10, "observe (the spend cap's rollback runs in it) does not queue on the state's lock behind the write")
        self.assertEqual(self.state()["keys"]["unit-tests"]["entry"], "unit-tests", "observe saw the promotion's write")
        _, err = p.communicate(timeout=90)
        self.assertEqual(p.returncode, 0, err)
        s = self.state()
        self.assertEqual([pr["entry"] for pr in s["keys"]["unit-tests"]["promotions"]], ["unit-tests@50"],
                         "the promotion observe saw before its record is still recorded, once")
        self.assertEqual(s.get("promote"), {})
        self.assertEqual(len(self.writes()), 1)

    def test_a_due_promotion_is_dropped_when_the_key_is_routed_anew(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        state = os.path.join(self.env["CANARY_STATE"], "state.json")
        s = self.state()
        s["cap_inflight"] = {"at": D.iso(D.now()), "reason": "the listener's /state: spend.capped", "keys": ["unit-tests"], "before": '["unit-tests@50"]'}
        self.write(state, json.dumps(s))
        self.gate(READY)
        self.canaryd("tick")
        self.assertIn("unit-tests", self.state().get("promote") or {}, "held back by the cap, the promotion is due")
        s = self.state()
        s["cap_inflight"] = None
        self.write(state, json.dumps(s))
        self.route('["unit-tests@10"]', "2026-11-28T05:00:00Z")  # re-routed by hand: down to 10%, then back to 50%
        self.canaryd("observe")
        self.route('["unit-tests@50"]', "2026-11-28T05:10:00Z")
        self.canaryd("observe")
        self.gate(KEEP)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []), "the new routing is not promoted on the old one's KEEP")
        self.assertEqual(self.state().get("promote"), {})
        self.assertIn("promote-cancelled", [r["outcome"] for r in self.state()["recent"]])


class PromoteFresh(Listener):
    """A promotion is written only on a verdict at most PROMOTE_MAX_AGE old (from the check's finish), and a promoted key is checked on the very next tick (Nov 29:
    unit-tests was promoted at 19:27:54Z on the verdict of 18:11Z, 77 minutes old; 3 of its first 3 main runs on superci-4cpu went red)."""

    def jobs(self):
        with open(self.env["JOBS"]) as fh:
            return json.load(fh)

    def hold_with_a_verdict_of(self, minutes):
        """unit-tests@50, KEEP [ramp: ready] checked, its promotion held back by the cap's rollback in flight, its verdict made `minutes` old, the hold released.
        (The state is changed between two ticks, as the clock would have between them.)"""
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        state = os.path.join(self.env["CANARY_STATE"], "state.json")
        s = self.state()
        s["cap_inflight"] = {"at": D.iso(D.now()), "reason": "the listener's /state: spend.capped", "keys": ["unit-tests"], "before": '["unit-tests@50"]'}
        self.write(state, json.dumps(s))
        self.gate(READY)
        self.canaryd("tick")
        s = self.state()
        self.assertIn("unit-tests", s.get("promote") or {}, "held back by the cap, the promotion is due")
        s["cap_inflight"] = None
        s["promote"]["unit-tests"]["at"] = D.iso(D.now() - minutes * 60)
        self.write(state, json.dumps(s))

    def test_a_ready_verdict_77_minutes_old_does_not_promote_and_the_key_is_checked_first_on_the_next_tick(self):
        self.hold_with_a_verdict_of(77)
        calls = len(self.gate_calls())
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []), "a verdict of 18:11Z does not promote at 19:27Z")
        self.assertEqual(len(self.gate_calls()), calls, "the tick that found it stale only marks the key: it is checked on the next tick")
        self.assertIn("unit-tests", self.state().get("promote") or {}, "the promotion stays due")
        self.assertEqual(D.due(self.state(), D.now()), ["unit-tests"], "and the key is due now, not in an interval")
        self.canaryd("tick")
        self.assertEqual(len(self.gate_calls()), calls + 1, "the next tick checks it")
        self.assertEqual(self.jobs(), ["unit-tests"], "and a fresh [ramp: ready] verdict promotes")
        self.assertEqual(len(self.writes()), 1, self.writes())
        self.assertIn("promoted", [r["outcome"] for r in self.state()["recent"]])

    def test_a_verdict_29_minutes_old_promotes(self):
        self.hold_with_a_verdict_of(29)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["unit-tests"])
        self.assertEqual(len(self.writes()), 1, self.writes())

    def test_a_verdict_31_minutes_old_does_not_promote(self):
        """The boundary of PROMOTE_MAX_AGE (30 minutes): one minute past it the promotion waits for a fresh check."""
        self.hold_with_a_verdict_of(31)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []))

    def test_the_stale_key_is_rechecked_before_any_other_due_key(self):
        self.route('["unit-tests@50","test-go@50"]')
        self.canaryd("observe")
        self.gate(KEEP)
        self.canaryd("tick")
        s = self.state()
        s["promote"] = {"unit-tests": {"entry": "unit-tests@50", "at": D.iso(D.now() - 77 * 60), "verdict": "canary unit-tests@50: KEEP   [ramp: ready]"}}
        s["keys"]["test-go"]["last"]["at"] = D.iso(D.now() - 100_000)  # test-go has waited far longer
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.canaryd("tick")  # finds the verdict stale, marks the key
        self.assertEqual(self.writes(), [])
        s = self.state()
        s["keys"]["test-go"]["last"]["at"] = D.iso(D.now() - 100_000)
        self.write(os.path.join(self.env["CANARY_STATE"], "state.json"), json.dumps(s))
        self.assertEqual(D.due(self.state(), D.now())[0], "unit-tests", "the stale key goes before the key that has waited longest")

    def test_a_recheck_that_is_no_longer_ready_drops_the_stale_promotion(self):
        self.hold_with_a_verdict_of(77)
        self.canaryd("tick")
        self.gate(KEEP)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []))
        self.assertEqual(self.state().get("promote"), {}, "a KEEP that is not [ramp: ready] ends the promotion: it is written on a current verdict only")
        self.assertEqual(D.due(self.state(), D.now()), [], "and the key waits its interval again")

    def test_a_promotion_makes_the_key_due_on_the_next_tick(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["unit-tests"])
        s = self.state()
        self.assertEqual(D.due(s, D.now()), ["unit-tests"], "the widened key is due at once, before observe has even seen the new routing")
        self.assertIn("due-now", [r["outcome"] for r in s["recent"]], "and the notice says so")
        self.assertTrue(s["keys"]["unit-tests"]["promotions"][-1].get("due_now"), "the promotion's record says it")
        calls = len(self.gate_calls())
        self.canaryd("tick")
        self.assertEqual(len(self.gate_calls()), calls + 1, "the very next tick checks it")
        self.assertEqual(len(self.writes()), 1, "and never promotes twice")

    def test_a_key_made_due_is_checked_once_and_then_waits_its_interval(self):
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.canaryd("observe")
        self.canaryd("tick")
        s = self.state()
        self.assertEqual(D.due(s, D.now()), [], "checked after its promotion, the key is on its interval")
        self.assertFalse(s["keys"]["unit-tests"].get("due_now"))


class CoRoute(Listener):
    """Keys that hand data through a fleet-local cache share a fleet (coroute.json: verify-android-owner's plan and journey; journey restores the APK cache with
    fail-on-cache-miss). Nov 29: plain-world-bake's bundle-tests was routed to superci while bake stayed on Blacksmith and failed on the cache miss; megpt #40149 has
    since given that miss a neutral way out, so that pair is in no group."""

    PLAN, JOURNEY = "verify-android-owner/plan", "verify-android-owner/journey"
    GROUP = "[verify-android-owner/journey, verify-android-owner/plan]"

    def jobs(self):
        with open(self.env["JOBS"]) as fh:
            return json.load(fh)

    def outcomes(self):
        return [r["outcome"] for r in self.state()["recent"]]

    def split_notes(self):
        return [r for r in self.state()["recent"] if r["outcome"] == "coroute-split"]

    def test_routing_journey_without_plan_is_noted_as_a_split_naming_the_group_and_observe_goes_on(self):
        self.route(f'["{self.JOURNEY}@50"]')
        o = self.canaryd("observe")
        self.assertEqual(o.returncode, 0, o.stderr)
        notes = self.split_notes()
        self.assertEqual(len(notes), 1, self.outcomes())
        self.assertIn(self.GROUP, notes[0]["text"])
        self.assertIn(f"{self.JOURNEY} routed, {self.PLAN} not", notes[0]["text"])
        self.assertEqual(self.state()["coroute"]["splits"], [notes[0]["text"]], "and status keeps it")
        self.assertIn(self.JOURNEY, self.state()["keys"], "the key is tracked as ever")
        self.canaryd("observe")
        self.assertEqual(len(self.split_notes()), 1, "said once, not every minute")
        self.assertIn(self.GROUP, self.canaryd("status").stdout)

    def test_routing_both_together_is_whole_and_a_split_that_is_completed_is_noted_ok(self):
        self.route(f'["{self.JOURNEY}@50"]')
        self.canaryd("observe")
        self.route(f'["{self.PLAN}@50","{self.JOURNEY}@50"]', "2026-11-28T05:00:00Z")
        self.canaryd("observe")
        self.assertEqual([o for o in self.outcomes() if o.startswith("coroute")], ["coroute-split", "coroute-ok"])
        self.assertIsNone(self.state()["coroute"])

    def test_the_members_of_a_group_at_different_shares_are_a_split(self):
        self.route(f'["{self.PLAN}@50","{self.JOURNEY}@10"]')
        self.canaryd("observe")
        self.assertEqual(len(self.split_notes()), 1, self.outcomes())
        self.assertIn(f"routed at different shares: {self.JOURNEY}@10, {self.PLAN}@50", self.split_notes()[0]["text"])

    def test_a_star_routes_every_group_whole(self):
        self.route('["*"]')
        self.canaryd("observe")
        self.assertEqual([o for o in self.outcomes() if o.startswith("coroute")], [])

    def test_plain_world_bakes_keys_are_in_no_group(self):
        self.route('["bundle-tests@50"]')
        self.canaryd("observe")
        self.assertEqual([o for o in self.outcomes() if o.startswith("coroute")], [])

    def test_a_group_file_that_cannot_be_read_is_said_and_observe_goes_on(self):
        bad = os.path.join(self.tmp, "bad-coroute.json")
        self.write(bad, "{not json")
        self.route(f'["{self.JOURNEY}@50"]')
        o = self.canaryd("observe", CANARY_COROUTE=bad)
        self.assertEqual(o.returncode, 0, o.stderr)
        self.assertIn("coroute-unreadable", self.outcomes())
        self.assertIn(self.JOURNEY, self.state()["keys"])

    def test_promoting_one_member_while_the_other_stays_at_50_is_refused_and_the_group_is_promoted_together_when_ready(self):
        self.route(f'["{self.PLAN}@50","{self.JOURNEY}@50"]')
        self.canaryd("observe")
        self.gate("print('canary @JOB@: KEEP' + ('   [ramp: ready]' if job == 'journey' else ''))\n")  # plan has no ramp-ready verdict
        self.canaryd("tick")
        self.assertEqual(self.jobs(), [f"{self.PLAN}@50", f"{self.JOURNEY}@50"], "journey is ready alone: not promoted")
        self.assertEqual(self.writes(), [])
        refused = [r for r in self.state()["recent"] if r["outcome"] == "coroute-refused"]
        self.assertEqual(len(refused), 1, self.outcomes())
        self.assertIn(self.GROUP, refused[0]["text"])
        self.assertIn(self.JOURNEY, self.state().get("promote") or {}, "it stays due")
        self.canaryd("tick")
        self.assertEqual(len([r for r in self.state()["recent"] if r["outcome"] == "coroute-refused"]), 1, "said once")
        # both ready on fresh verdicts: promoted together, in one write
        self.gate(READY)
        for k in (self.PLAN, self.JOURNEY):
            self.age(k, 10_000)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), [self.PLAN, self.JOURNEY], "the whole group, in one write")
        self.assertEqual(len(self.writes()), 1, self.writes())

    def test_promoting_a_group_member_whose_partner_is_not_routed_is_refused(self):
        self.route(f'["{self.JOURNEY}@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), ([f"{self.JOURNEY}@50"], []))
        self.assertIn("coroute-refused", self.outcomes())

    def test_a_key_outside_every_group_is_promoted_as_before(self):
        self.route(f'["test-go@50","{self.JOURNEY}@50","{self.PLAN}@50"]')
        self.canaryd("observe")
        self.gate("print('canary @JOB@: KEEP' + ('   [ramp: ready]' if job == 'test-go' else ''))\n")
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["test-go", f"{self.JOURNEY}@50", f"{self.PLAN}@50"])
        self.assertEqual(len(self.writes()), 1)

class CoRouteRollback(Listener):
    """A rollback takes the whole co-routed group (the operator's ruling, Nov 29): a verdict of harm on one member, from the gate or from the fast rule's direct
    rollback, takes every routed member out of SUPERCI_JOBS in its one write, with one note naming the group; keys outside the group stay. A group file
    that cannot be read never holds a rollback back: the key leaves alone."""

    GROUP = "[unit-tests, verify-tools]"
    HARM_UNIT_TESTS = "print('canary ' + job + (': FAIL wall p90 1.9x' if job == 'unit-tests' else ': KEEP'))\nraise SystemExit(3 if job == 'unit-tests' else 0)\n"

    def setUp(self):
        super().setUp()
        self.env["CANARY_COROUTE"] = os.path.join(self.tmp, "groups.json")
        self.write(self.env["CANARY_COROUTE"], json.dumps({"groups": [{"keys": ["unit-tests", "verify-tools"], "why": "a cache handoff"}]}))
        self.route('["test-go","unit-tests@50","verify-tools@50"]')
        self.canaryd("observe")

    def jobs(self):
        with open(self.env["JOBS"]) as fh:
            return fh.read()

    def notes(self, outcome):
        return [r for r in self.state()["recent"] if r["outcome"] == outcome]

    def test_the_gates_rollback_of_one_member_takes_every_member_in_one_write_and_leaves_other_keys(self):
        self.gate(self.HARM_UNIT_TESTS)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), '["test-go"]', "unit-tests and its partner verify-tools leave; test-go, in no group, stays")
        self.assertEqual(len(self.writes()), 1, self.writes())
        keys = self.state()["keys"]
        self.assertEqual({k: keys[k]["listed"] for k in ("test-go", "unit-tests", "verify-tools")}, {"test-go": True, "unit-tests": False, "verify-tools": False})
        self.assertEqual(len(keys["verify-tools"]["rollbacks"]), 1)
        self.assertIn("with unit-tests, its co-routed partner", keys["verify-tools"]["rollbacks"][0]["line"])
        notes = self.notes("coroute-rollback")
        self.assertEqual(len(notes), 1, [r["outcome"] for r in self.state()["recent"]])
        self.assertEqual((notes[0]["key"], notes[0]["keys"]), ("unit-tests", ["verify-tools"]))
        self.assertIn(self.GROUP, notes[0]["text"])
        self.canaryd("observe")
        self.assertEqual((len(self.writes()), self.notes("coroute-split")), (1, []), "the group left whole: nothing split, nothing more to write")

    def test_a_group_file_that_cannot_be_read_rolls_the_key_back_alone_and_says_so(self):
        self.write(self.env["CANARY_COROUTE"], "{not json")
        self.gate(self.HARM_UNIT_TESTS)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), '["test-go","verify-tools@50"]', "the rollback is not held back: unit-tests leaves alone")
        notes = [r for r in self.notes("coroute-unreadable") if r.get("key") == "unit-tests"]
        self.assertEqual(len(notes), 1, self.state()["recent"])
        self.assertIn("unit-tests rolled back alone", notes[0]["text"])
        self.assertEqual(self.notes("coroute-rollback"), [])


class MeasureOnly(Listener):
    """A key in measure_only.json is checked and rolled back as any other but never promoted: megpt's ltb-bundles-shadow is a non-gating shadow workflow routed at @50
    so both fleets' walls and RAM compare like for like, and the whole job would end the comparison."""

    KEY = "ltb-bundles-shadow"

    def setUp(self):
        super().setUp()
        with open(os.path.join(HERE, "keys.json")) as fh:
            keys = json.load(fh)
        keys["keys"][self.KEY] = dict(keys["keys"]["unit-tests"], job=self.KEY, name=self.KEY)  # the key map (keymap.py build) is rebuilt from megpt-mono's workflows, not by this change
        self.env["CANARY_KEYS"] = os.path.join(self.tmp, "keys.json")
        self.write(self.env["CANARY_KEYS"], json.dumps(keys))

    def jobs(self):
        with open(self.env["JOBS"]) as fh:
            return json.load(fh)

    def notes(self, outcome):
        return [r for r in self.state()["recent"] if r["outcome"] == outcome]

    def test_the_list_in_force_names_ltb_bundles_shadow(self):
        self.assertEqual(D.measure_only_load(os.path.join(HERE, "measure_only.json")), {self.KEY})

    def test_a_fresh_ramp_ready_keep_writes_nothing_keeps_the_split_and_is_noted_once(self):
        self.route(f'["test-go","{self.KEY}@50"]')
        self.canaryd("observe")
        self.gate(READY)
        o = self.canaryd("tick")
        self.assertEqual(o.returncode, 0, o.stderr)
        self.assertEqual((self.jobs(), self.writes()), (["test-go", f"{self.KEY}@50"], []))
        self.assertIn(self.KEY, self.gate_calls(), "it is checked as ever")
        self.assertEqual(len(self.notes("measure-only")), 1, [r["outcome"] for r in self.state()["recent"]])
        self.assertEqual(self.notes("measure-only")[0]["key"], self.KEY)
        self.assertEqual(self.state().get("promote") or {}, {}, "no promotion is left due: status would say one is waiting")
        self.assertEqual(self.notes("promote-cancelled"), [])
        for _ in range(2):  # every later ready KEEP, at any tick
            self.age(self.KEY, 600)
            self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes(), len(self.notes("measure-only"))), (["test-go", f"{self.KEY}@50"], [], 1), "said once per key, not every tick")
        self.assertEqual(self.gate_calls().count(self.KEY), 3)
        self.assertEqual(self.metrics("CanaryPromote"), [])
        self.assertEqual(self.state()["keys"][self.KEY].get("promotions", []), [])

    def test_every_split_form_of_the_key_counts(self):
        self.route(f'["{self.KEY}@10"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), ([f"{self.KEY}@10"], []))

    def test_a_rollback_verdict_still_removes_it_from_superci_jobs(self):
        self.route(f'["test-go","{self.KEY}@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual(self.writes(), [], "held at @50 by the list")
        self.gate(HARM)
        self.age(self.KEY, 600)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["test-go"])
        k = self.state()["keys"][self.KEY]
        self.assertEqual((k["listed"], len(k["rollbacks"])), (False, 1))
        self.assertEqual(len(self.writes()), 1, "the one write is canary.sh remove's")

    def test_a_list_that_cannot_be_read_holds_every_promotion_and_never_a_check_or_a_rollback(self):
        bad = os.path.join(self.tmp, "bad-measure-only.json")
        self.write(bad, "{not json")
        self.env["CANARY_MEASURE_ONLY"] = bad
        self.route(f'["test-go@50","{self.KEY}@50","unit-tests@50"]')
        self.canaryd("observe")
        self.gate("print('canary @JOB@: KEEP' + ('   [ramp: ready]' if job != 'test-go' else ''))\n")
        o = self.canaryd("tick")
        self.assertEqual(o.returncode, 0, o.stderr)
        self.assertEqual((self.jobs(), self.writes()), (["test-go@50", f"{self.KEY}@50", "unit-tests@50"], []), "no key is promoted, measure-only or not")
        self.assertEqual(sorted(self.gate_calls()), sorted(["test-go", "unit-tests", self.KEY]), "every key is still checked")
        self.assertEqual(len(self.notes("measure-only-unreadable")), 1, [r["outcome"] for r in self.state()["recent"]])
        self.assertEqual(sorted(self.state()["promote"]), sorted(["unit-tests", self.KEY]), "the ready keys stay due")
        for k in ("test-go", "unit-tests", self.KEY):
            self.age(k, 600)
        self.gate("print('canary ' + job + (': FAIL wall p90 1.9x' if job == 'unit-tests' else ': KEEP'))\nraise SystemExit(3 if job == 'unit-tests' else 0)\n")
        self.canaryd("tick")
        self.assertEqual(self.jobs(), ["test-go@50", f"{self.KEY}@50"], "a rollback goes through")
        self.assertEqual(len(self.notes("measure-only-unreadable")), 1, "said once, not every tick")

    def test_a_missing_list_is_unreadable_too(self):
        self.env["CANARY_MEASURE_ONLY"] = os.path.join(self.tmp, "nowhere.json")
        self.route('["unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), (["unit-tests@50"], []))
        self.assertEqual(len(self.notes("measure-only-unreadable")), 1)

    def test_a_key_outside_the_list_is_still_promoted_in_the_same_tick_in_one_write(self):
        self.route(f'["{self.KEY}@50","unit-tests@50","test-go"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual(self.jobs(), [f"{self.KEY}@50", "unit-tests", "test-go"])
        self.assertEqual(len(self.writes()), 1, self.writes())
        self.assertEqual(len(self.notes("measure-only")), 1)
        self.assertEqual([d["Dimensions"][0]["Value"] for d in self.metrics("CanaryPromote")], ["unit-tests"])

    def test_a_coroute_group_with_a_measure_only_member_is_never_promoted(self):
        self.env["CANARY_COROUTE"] = os.path.join(self.tmp, "groups.json")
        self.write(self.env["CANARY_COROUTE"], json.dumps({"groups": [{"keys": [self.KEY, "unit-tests"], "why": "a cache handoff"}]}))
        self.route(f'["{self.KEY}@50","unit-tests@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        self.assertEqual((self.jobs(), self.writes()), ([f"{self.KEY}@50", "unit-tests@50"], []), "the member that may be promoted would leave the group at different shares")
        refused = self.notes("coroute-refused")
        self.assertEqual([r["key"] for r in refused], ["unit-tests"])
        self.assertIn("different shares", refused[0]["text"])
        self.assertEqual(len(self.notes("measure-only")), 1)

    def test_status_prints_measure_only_on_its_line_and_no_promotion_due(self):
        self.route(f'["test-go@50","{self.KEY}@50"]')
        self.canaryd("observe")
        self.gate(READY)
        self.canaryd("tick")
        out = self.canaryd("status").stdout
        line = next(l for l in out.splitlines() if l.startswith(f"{self.KEY}: "))
        self.assertIn("measure only", line)
        self.assertNotIn("measure only", next(l for l in out.splitlines() if l.startswith("test-go: ")))
        self.assertNotIn(f"-> {self.KEY} ", out, "no promotion is due for it")

    def test_the_loader_refuses_what_is_not_a_list_of_bare_keys(self):
        for body in ("[]", '{"keys": "x"}', '{"keys": [""]}', f'{{"keys": ["{self.KEY}@50"]}}', '{"keys": [1]}', "{"):
            f = os.path.join(self.tmp, "m.json")
            self.write(f, body)
            with self.assertRaises((ValueError, OSError), msg=body):
                D.measure_only_load(f)
        self.write(f, '{"keys": ["a", "b"], "why": "x"}')
        self.assertEqual(D.measure_only_load(f), {"a", "b"})


class Budget(Listener):
    def test_a_tick_checks_nothing_once_the_budget_is_at_the_floor_and_a_check_may_take(self):
        self.route('["test-go","unit-tests@50"]')
        self.canaryd("observe")
        open(self.env["GHLOG"], "w").close()
        self.canaryd("tick", APP_REMAINING="1540")
        self.assertEqual(self.gate_calls(), [], "1,540 left: a check may take 50 reads before gate.py asks again, so none starts")
        k = self.state()["keys"]
        self.assertEqual({key: k[key]["last"]["outcome"] for key in k}, {"test-go": "nocheck", "unit-tests": "nocheck"})
        self.assertIn("1540 GitHub reads left", k["test-go"]["last"]["text"])
        with open(self.env["GHLOG"]) as fh:
            self.assertEqual([line.split("\t")[1] for line in fh if "actions/variables" in line], [], "and canary.sh's read of SUPERCI_JOBS is not spent either")

    def test_the_model_keeps_120_keys_over_the_floor_at_peak(self):
        p = subprocess.run([sys.executable, "-B", os.path.join(HERE, "readmodel.py")], capture_output=True, text=True)
        rows = {int(line.split()[0]): line.split() for line in p.stdout.splitlines() if line.split() and line.split()[0].isdigit()}
        self.assertIn(120, rows, p.stdout + p.stderr)
        keys, workflows, cadence, total = int(rows[120][0]), int(rows[120][1]), int(rows[120][2]), float(rows[120][-1])
        self.assertGreaterEqual(workflows, 40, "the 120 keys span megpt-mono's workflows with a 4cpu or 8cpu key")
        self.assertLess(total, 5000 - 1500, "120 keys at peak read under what the floor leaves")
        self.assertEqual(cadence, 3600, "each of 120 keys is checked once an hour")
        self.assertLess(float(rows[3][-1]), total)


class KeyMap(unittest.TestCase):
    """keymap.py build: megpt-mono's switched runs-on lines to each key's workflow, job id and leg name."""
    WF = {
        "ci.yml": "on:\n  pull_request:\njobs:\n  gates:\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"ci/gates\"') || contains(vars.SUPERCI_JOBS, '\"*\"')) && 'superci-4cpu' || 'b' }}\n"
                  "  pages:\n    name: page ${{ matrix.page }}\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"pages\"')) && 'superci-8cpu' || 'b' }}\n"
                  "  call:\n    name: build\n    uses: ./.github/workflows/lib.yml\n",
        "other.yml": "on: [push]\njobs:\n  gates:\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"other/gates\"')) && 'superci-4cpu' || 'b' }}\n"
                     "  echo:\n    name: ${{ inputs.x }}\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"echo\"')) && 'superci-4cpu' || 'b' }}\n",
        "lib.yml": "on:\n  workflow_call:\njobs:\n  compile:\n    name: compile\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"compile\"')) && 'superci-4cpu' || 'b' }}\n",
    }

    def test_each_key_resolves_to_its_workflow_and_the_name_its_legs_carry(self):
        with tempfile.TemporaryDirectory() as d:
            for f, text in self.WF.items():
                with open(os.path.join(d, f), "w") as fh:
                    fh.write(text)
            p = subprocess.run([sys.executable, "-B", os.path.join(HERE, "keymap.py"), "build", d, "--sha", "abc"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        keys = json.loads(p.stdout)["keys"]
        self.assertEqual(keys["ci/gates"], {"workflow": "ci.yml", "job": "gates", "name": "gates", "sizes": [4]})
        self.assertEqual(keys["other/gates"]["workflow"], "other.yml")
        self.assertEqual((keys["pages"]["name"], keys["pages"]["sizes"]), ("page *", [8]))
        self.assertEqual((keys["compile"]["workflow"], keys["compile"]["name"]), ("ci.yml", "build / compile"), "a reusable workflow's job runs in its caller's runs")
        self.assertIn("named by an expression alone", keys["echo"]["unresolved"])

    MANY = {
        "ci.yml": "on:\n  pull_request:\njobs:\n  call:\n    name: build\n    uses: ./.github/workflows/lib.yml\n  paged:\n    name: page ${{ matrix.page }}\n    uses: ./.github/workflows/queue.yml\n",
        "nightly.yml": "on:\n  schedule:\njobs:\n  call:\n    uses: ./.github/workflows/lib.yml\n  again:\n    name: Again\n    uses: ./.github/workflows/queue.yml\n",
        "other.yml": "on:\n  push:\njobs:\n  nested:\n    uses: ./.github/workflows/mid.yml\n  also:\n    uses: ./.github/workflows/mid.yml\n",
        "lib.yml": "on:\n  workflow_call:\n  workflow_dispatch:\njobs:\n  compile:\n    name: compile ${{ matrix.n }}\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"compile\"')) && 'superci-4cpu' || 'b' }}\n",
        "queue.yml": "on:\n  workflow_call:\njobs:\n  queue:\n    name: Queue\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"queue\"')) && 'superci-2cpu' || 'b' }}\n",
        "mid.yml": "on:\n  workflow_call:\njobs:\n  inner:\n    uses: ./.github/workflows/leaf.yml\n",
        "leaf.yml": "on:\n  workflow_call:\njobs:\n  leaf:\n    runs-on: ${{ (contains(vars.SUPERCI_JOBS, '\"leaf\"')) && 'superci-2cpu' || 'b' }}\n",
    }

    def build(self, workflows):
        with tempfile.TemporaryDirectory() as d:
            for f, text in workflows.items():
                with open(os.path.join(d, f), "w") as fh:
                    fh.write(text)
            p = subprocess.run([sys.executable, "-B", os.path.join(HERE, "keymap.py"), "build", d, "--sha", "abc"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["keys"]

    def test_a_reusable_workflow_with_several_callers_or_runs_of_its_own_resolves_to_every_workflow_its_legs_are_in(self):
        keys = self.build(self.MANY)
        compile_ = keys["compile"]
        self.assertEqual(compile_.get("legs"), [{"workflow": "lib.yml", "name": "compile *"}, {"workflow": "ci.yml", "name": "build / compile *"},
                                                {"workflow": "nightly.yml", "name": "call / compile *"}],
                         "its own runs (it has workflow_dispatch) by its bare name, each caller's by `<caller job name> / <its name>`")
        self.assertEqual((compile_["workflow"], compile_["name"], compile_["job"], compile_["sizes"]), ("lib.yml", "compile *", "compile", [4]), "the first of its legs, as the one-workflow shape reads it")
        self.assertEqual(compile_.get("bare"), "compile *")
        self.assertEqual(keys["queue"].get("legs"), [{"workflow": "ci.yml", "name": "page * / Queue"}, {"workflow": "nightly.yml", "name": "Again / Queue"}],
                         "a reusable workflow only its callers run, with several of them, is judged over each caller's runs")

    def test_a_key_in_a_run_nested_two_deep_stays_unresolved_and_says_why(self):
        keys = self.build(self.MANY)
        self.assertIn("nested two deep", keys["leaf"].get("unresolved", ""))


if __name__ == "__main__":
    unittest.main()
