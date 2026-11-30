import atexit
import collections
import contextlib
import dataclasses
import http.server
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from statistics import NormalDist

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gate as G  # noqa: E402

T = G.T

# No test reaches the listener: the token command is a stub from here on, so nothing here runs deploy/ssh.sh.
_STUBS = tempfile.mkdtemp()
atexit.register(shutil.rmtree, _STUBS, True)


def stub(name, body):
    path = os.path.join(_STUBS, name)
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)
    return path


# aws and gh are stubs ahead of any on the machine's PATH for the whole file, so no test reaches a real CLI and the keys behind it. aws answers the
# superci account's identity check (timeline.require_ci_runners, which every T.aws call runs first) and, as an account that has none, the reads the
# gate makes of CloudWatch and the claims bucket (no datapoints, no alarm, no claim); any other call fails. gh refuses all. Without them these ran
# against whoever's keys the host held, or none, and every test that reached an AWS read failed there. A test that wants data has its own T.aws.
stub("aws", """case "$*" in
  *get-caller-identity*) echo 243891825325 ;;
  *get-metric-statistics*) echo '{"Datapoints": []}' ;;
  *describe-alarm-history*) echo '{"AlarmHistoryItems": []}' ;;
  *describe-alarms*) echo '{"MetricAlarms": []}' ;;
  *list-objects-v2*) echo null ;;
  *) echo "stub aws: no network in tests" >&2; exit 1 ;;
esac
""")
stub("gh", 'echo "stub gh: no network in tests" >&2\nexit 1\n')
os.environ["PATH"] = _STUBS + os.pathsep + os.environ.get("PATH", "")

APP_TOKEN = "ghs_apptoken_for_the_tests"
TOKEN_OK = stub("token_ok", f"printf '{{\"token\":\"{APP_TOKEN}\",\"expires\":\"2999-01-01T00:00:00Z\"}}\\n200\\n'\n")
# A listener that answers by scope (the stub finds it in SUPERCI_TOKEN_SCOPE): a token of its own for each, or, for a scope named in
# REFUSE_SCOPES, the listener's own refusal of a permission the installation lacks (HTTP 422). SCOPE_ASKS logs each scope asked for.
VARS_TOKEN = "ghs_variables_token_for_the_tests"
LIMITS_TOKEN = "ghs_contents_token_for_the_tests"
TOKEN_SCOPED = stub("token_scoped", """scope=${SUPERCI_TOKEN_SCOPE:-actions}
[ -n "${SCOPE_ASKS-}" ] && echo "$scope" >> "$SCOPE_ASKS"
case ",${REFUSE_SCOPES-}," in
  *,"$scope",*) printf 'the superci App installation lacks the repository permission "%s"\\n422\\n' "$scope"; exit 0 ;;
esac
case "$scope" in
  variables) t=@VARS@ ;;
  contents) t=@LIMITS@ ;;
  *) t=@APP@ ;;
esac
printf '{"token":"%s","expires":"2999-01-01T00:00:00Z"}\\n200\\n' "$t"
""".replace("@VARS@", VARS_TOKEN).replace("@LIMITS@", LIMITS_TOKEN).replace("@APP@", APP_TOKEN))
TOKEN_DOWN = stub("token_down", "echo 'ssh: connect to host: Connection timed out' >&2\nexit 255\n")
os.environ["SUPERCI_APP_TOKEN_CMD"] = TOKEN_OK
os.environ["SUPERCI_TEST"] = "1"  # the token command is honoured only under this flag


def obs(wall, queue=2.0, ok=True, fleet="superci", run=None, sha="a", branch="x", job_id=None, timed_out=False, attempt=1, cancelled=False):
    n = next(_ids)
    return G.Obs(job_id or n, run or n, sha, branch, fleet, ok and not cancelled, queue, wall, timed_out, attempt, cancelled)


_ids = iter(range(1, 10 ** 6))


def rows_by_name(rows):
    return {r.name: r for r in rows}


def spread_around(centre, half, n=20):
    """n samples centred on `centre`, IQR about half the width: a tight sample that leaves a verdict out of the noise."""
    return [centre + half * (2 * i / (n - 1) - 1) for i in range(n)]


def fleet(walls, queues=None, **kw):
    queues = queues or [2.0] * len(walls)
    return [obs(w, q, **kw) for w, q in zip(walls, queues)]


B = fleet(spread_around(100, 10, 40), spread_around(3, 1, 40), fleet="blacksmith")  # wall p50 100, p90 ~118; queue p50 3, p90 ~3.9


def judge(S, ceiling=200.0, unexplained=(0.5,) * 10, base=B):
    return rows_by_name(G.evaluate_job(S, base, ceiling, list(unexplained)))


def printed(rows, name):
    with contextlib.redirect_stdout(io.StringIO()):
        return G.print_rows("t", rows, name)


class Gate1(unittest.TestCase):
    def good(self, **kw):
        return fleet(spread_around(80, 2, 10), spread_around(1, 0.2, 10), **kw)

    def test_a_job_at_parity_passes_every_row(self):
        rows = judge(self.good())
        self.assertEqual({n: r.status for n, r in rows.items()}, {n: G.PASS for n in rows}, [r for r in rows.values() if r.status != G.PASS])
        self.assertEqual(len(rows), 7)

    def test_n_counts_runs_not_shards(self):
        shards = [obs(80, run=1) for _ in range(30)]
        self.assertEqual(judge(shards)["n (superci runs)"].status, G.FAIL)
        self.assertEqual(judge(shards)["n (superci runs)"].value, "1")
        self.assertEqual(judge(fleet([80] * 5))["n (superci runs)"].status, G.PASS)

    def test_wall_p50_over_blacksmiths_fails_and_just_under_it_passes(self):
        self.assertEqual(judge(fleet(spread_around(130, 2, 10)))["wall p50"].status, G.FAIL)
        self.assertEqual(judge(fleet(spread_around(99, 0.5, 10)))["wall p50"].status, G.PASS)

    def test_wall_p90_is_held_to_the_smaller_of_ten_percent_over_and_the_ceiling(self):
        slow_tail = fleet(spread_around(150, 2, 20))  # p90 ~150: over 1.1 x B p90 (~130), from 20 runs (a p90 of fewer is NOISE, and 4 slow runs of 20 are chance: PlainTailMargin)
        self.assertEqual(judge(slow_tail, ceiling=None)["wall p90"].status, G.FAIL)
        tail_120 = fleet([80] * 8 + [115, 115])  # p90 115 < 1.1 x B p90 (118.8)
        self.assertEqual(judge(tail_120, ceiling=None)["wall p90"].status, G.PASS)
        self.assertEqual(judge(tail_120, ceiling=100.0)["wall p90"].status, G.FAIL)
        self.assertIn("ceiling 100", judge(tail_120, ceiling=100.0)["wall p90"].threshold)

    def test_queue_wait_p50_and_p90(self):
        self.assertEqual(judge(fleet([80] * 10, [20.0] * 10))["queue wait p50"].status, G.FAIL)
        self.assertEqual(judge(fleet([80] * 10, [1.0] * 10))["queue wait p50"].status, G.PASS)
        within = fleet([80] * 10, [1.0] * 8 + [6.5, 6.5])  # B p90 ~3.9 + 3 s = ~6.9
        self.assertEqual(judge(within)["queue wait p90"].status, G.PASS)
        beyond = fleet([80] * 10, [1.0] * 8 + [9.0, 9.0])
        self.assertEqual(judge(beyond)["queue wait p90"].status, G.FAIL)

    def test_failures_pass_within_blacksmiths_rate_plus_one_and_fail_beyond(self):
        S = self.good() + [obs(30, ok=False, sha=f"s{i}") for i in range(1)]
        self.assertEqual(judge(S)["failures (superci)"].status, G.PASS)
        S = self.good() + [obs(30, ok=False, sha=f"s{i}") for i in range(3)]
        self.assertEqual(judge(S)["failures (superci)"].status, G.FAIL)

    def test_a_failure_blacksmith_or_main_has_on_the_same_commit_is_not_superci_s(self):
        fails = [obs(30, ok=False, sha=f"s{i}") for i in range(3)]
        bad_b = B + [obs(30, ok=False, sha="s0", fleet="blacksmith"), obs(30, ok=False, sha="s1", fleet="blacksmith")]
        row = judge(self.good() + fails, base=bad_b)["failures (superci)"]
        self.assertEqual(row.value, "1 of 13 (1 legs)")
        self.assertEqual(row.status, G.PASS)
        self.assertIn("2 more", row.note)
        main_on_blacksmith = obs(30, ok=False, sha="s2", fleet="blacksmith", branch="main")
        row = judge(self.good() + fails, base=B + [main_on_blacksmith])["failures (superci)"]
        self.assertEqual(row.value, "2 of 13 (2 legs)", "main's run on Blacksmith failed the same commit")

    def test_unexplained_time_must_be_under_two_seconds_at_p50(self):
        self.assertEqual(judge(self.good(), unexplained=[1.0] * 9)["unexplained p50 (timeline)"].status, G.PASS)
        self.assertEqual(judge(self.good(), unexplained=[2.0] * 9)["unexplained p50 (timeline)"].status, G.FAIL)
        self.assertEqual(judge(self.good(), unexplained=[])["unexplained p50 (timeline)"].status, G.FAIL)

    def test_a_pass_inside_the_noise_is_not_a_pass(self):
        noisy = fleet([60, 62, 64, 70, 75, 95, 96, 97, 98, 99])  # p50 85 against 100: margin 15 but IQR 31
        row = judge(noisy)["wall p50"]
        self.assertEqual(row.status, G.NOISE)
        self.assertIn("add runs", row.note)
        self.assertEqual(printed(G.evaluate_job(noisy, B, None, [0.5] * 10), "gate 1"), 1, "noise only: inconclusive, still exit 1")

    def test_no_baseline_fails_the_comparisons_instead_of_passing_them(self):
        rows = judge(self.good(), base=[])
        for n in ("wall p50", "wall p90", "queue wait p50", "queue wait p90"):
            self.assertEqual(rows[n].status, G.FAIL, n)

    def test_the_ceiling_comes_from_the_ci_limits_row(self):
        tsv = "# c\nlint-test-backend.yml\t*\t1370\tn\nlint-test-backend.yml\tverify-tools\t625\tp50 99\nlint-test-backend.yml\ttest-go\t130\tp50 63\n"
        limits = G.parse_limits(tsv)
        self.assertEqual(limits[("lint-test-backend.yml", "verify-tools")], 625.0)
        self.assertEqual(limits[("lint-test-backend.yml", "test-go")], 130.0)

    def test_a_matrix_leg_belongs_to_its_job(self):
        self.assertTrue(G.matches("verify-tools", "verify-tools"))
        self.assertTrue(G.matches("hermetic (3)", "hermetic"))
        self.assertFalse(G.matches("hermetic-infra", "hermetic"))

    def test_the_exit_code_is_zero_only_on_pass(self):
        rows = G.evaluate_job(self.good(), B, 200.0, [0.5] * 10)
        self.assertEqual(printed(rows, "gate 1"), 0)
        slow = G.evaluate_job(fleet(spread_around(150, 2, 10)), B, 200.0, [0.5] * 10)
        self.assertEqual(printed(slow, "gate 1"), 1)


class Sources(unittest.TestCase):
    def test_a_sample_is_evenly_spread_and_the_same_on_every_rerun(self):
        items = list(range(1000))
        picked = G.sample(items, 100)
        self.assertEqual(picked, G.sample(items, 100))
        self.assertEqual((picked[0], picked[1], picked[-1]), (0, 10, 990))
        self.assertEqual(G.sample([1, 2], 100), [1, 2])

    def test_runs_the_listing_could_not_read_fail_the_verdict_unless_allowed(self):
        class Gh:
            skipped = [7, 9]
        self.assertEqual(G.unread(Gh)[0].status, G.FAIL)
        self.assertEqual(G.unread(Gh, 2)[0].status, G.PASS)
        self.assertEqual(G.unread(type("Clean", (), {})), [])

    def test_the_noise_floor_is_run_to_run_not_leg_to_leg(self):
        legs = [obs(w, run=r) for r, ws in enumerate(([10, 100, 200], [11, 101, 201], [9, 99, 199], [10, 100, 200]), 1) for w in ws]
        self.assertLess(G.run_spread(legs, lambda o: o.wall), 2.0)
        self.assertGreater(G.iqr([o.wall for o in legs]), 80)


class FailedRunsBound(unittest.TestCase):
    """Nov 28 07:36Z: unit-tests rolled back on 22 failed legs of 491 against `B rate 1.9% x 491 + 1 = 10.2`, though 15 of them were one PR's run
    and none was superci's. The failures row counts runs, not legs, and the allowance is the binomial bound at FALSE_ROLLBACK_RATE."""
    QUIET = {n: "OK" for n in G.ROLLBACK_ALARMS}

    @staticmethod
    def runs(fleet_name, n, failed=(), legs=1, first=1, tag="s"):
        """n runs of `legs` legs, run ids first..first+n-1; every leg of a run whose index is in `failed` is red, on a commit of its own."""
        out = []
        for i in range(n):
            for leg in range(legs):
                red = i in failed
                out.append(obs(100.0 if fleet_name == "blacksmith" else 80.0, 2.0, ok=not red, fleet=fleet_name, run=first + i, sha=f"{tag}{first + i}-{leg}" if red else tag))
        return out

    def blacksmith(self, n=238, failed=36):
        return self.runs("blacksmith", n, set(range(failed)), first=500_000, tag="b")

    def rows(self, S, B):
        return rows_by_name(G.evaluate_job(S, B, 200.0, [0.5] * 10))

    def test_one_run_that_fails_fifteen_legs_is_one_failed_run(self):
        S = self.runs("superci", 1, {0}, legs=15, first=9000) + self.runs("superci", 28, legs=2, first=9001)
        row = self.rows(S, self.blacksmith())["failures (superci)"]
        self.assertEqual(row.value, "1 of 29 (15 legs)")
        self.assertEqual(row.status, G.PASS)
        self.assertEqual(G.canary_verdict(list(self.rows(S, self.blacksmith()).values()), self.QUIET), [])

    def rollback(self, S):
        """The failures row's reason, if the canary rolls back on it (a run of nothing but failures has no wall time to compare, which is not this row's)."""
        return [r for r in G.canary_verdict(list(self.rows(S, self.blacksmith()).values()), self.QUIET) if r.startswith("failures")]

    def test_a_fault_in_every_run_rolls_back_by_ten_runs_and_the_line_carries_the_bound(self):
        reasons = self.rollback(self.runs("superci", 10, set(range(10))))
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn("failures (superci): 10 of 10 (10 legs) vs <= 5 at a 1% false-rollback bound (Blacksmith 36/238 runs = 15.1%)", reasons[0])
        first = next(n for n in range(1, 11) if self.rollback(self.runs("superci", n, set(range(n)))))
        self.assertLessEqual(first, 10)

    def test_a_fault_in_half_the_runs_rolls_back_by_twenty_runs_and_the_line_carries_the_bound(self):
        reasons = self.rollback(self.runs("superci", 20, set(range(0, 20, 2))))
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn("failures (superci): 10 of 20 (10 legs) vs <= 7 at a 1% false-rollback bound (Blacksmith 36/238 runs = 15.1%)", reasons[0])
        first = next(n for n in range(1, 21) if self.rollback(self.runs("superci", n, set(range(0, n, 2)))))
        self.assertLessEqual(first, 20)

    def test_seven_failed_runs_of_twenty_nine_against_blacksmith_s_thirty_six_of_two_hundred_thirty_eight_is_noise(self):
        S = self.runs("superci", 29, set(range(7)), first=9000)
        rows = self.rows(S, self.blacksmith())
        row = rows["failures (superci)"]
        self.assertEqual((row.value, row.status), ("7 of 29 (7 legs)", G.PASS))
        self.assertEqual(row.threshold, "<= 9 at a 1% false-rollback bound (Blacksmith 36/238 runs = 15.1%)")
        self.assertEqual(G.canary_verdict(list(rows.values()), self.QUIET), [])

    def test_a_blacksmith_run_counts_failed_once_however_many_of_its_legs_failed(self):
        B = self.runs("blacksmith", 238, set(range(12)), legs=3, first=500_000, tag="b")  # 12 of 238 runs, 36 of 714 legs
        self.assertEqual(self.rows(self.runs("superci", 5), B)["failures (superci)"].threshold,
                         "<= 2 at a 1% false-rollback bound (Blacksmith 12/238 runs = 5.0%)")

    def test_the_bound_is_the_smallest_k_whose_tail_is_at_most_the_false_rollback_rate(self):
        self.assertTrue(hasattr(G, "run_failure_allowance"), "the bound is a function of its own")
        p = 36 / 238
        self.assertEqual([G.run_failure_allowance(29, p, a) for a in (0.05, 0.01, 0.001)], [8, 9, 11])
        self.assertEqual([G.run_failure_allowance(n, p, 0.01) for n in (10, 20, 29)], [5, 7, 9])
        self.assertEqual(G.FALSE_ROLLBACK_RATE, 0.01)
        self.assertEqual(G.run_failure_allowance(29, p), 9, "the default is the module's rate")

    def test_the_bound_at_its_edges(self):
        self.assertTrue(hasattr(G, "run_failure_allowance"))
        self.assertEqual(G.run_failure_allowance(29, 0.0), 1, "a clean baseline still lets one run fail: one red run is not evidence")
        self.assertEqual(G.run_failure_allowance(1, 0.0), 1)
        self.assertEqual(G.run_failure_allowance(29, 1.0), 29, "every Blacksmith run fails: nothing exceeds it")
        self.assertEqual(G.run_failure_allowance(0, 0.15), 0, "no runs")
        verdict = lambda failed: G.canary_verdict(list(self.rows(self.runs("superci", 10, failed), self.runs("blacksmith", 40)).values()), self.QUIET)
        one, two = verdict({0}), verdict({0, 1})
        self.assertEqual((one, len(two)), ([], 1), "against a clean baseline one failed run keeps, two roll back")

    def test_the_bound_matches_an_exact_sum_and_holds_for_a_long_canary(self):
        # Review of #89: math.comb(n, i) * p ** i overflowed a float from n = 1,030 runs, so the gate crashed and canary.sh said NO CHECK.
        from fractions import Fraction

        def exact(n, p, a):
            tail = Fraction(0)
            for k in range(n, -1, -1):
                term = math.comb(n, k) * p ** k * (1 - p) ** (n - k)
                if tail + term > a:
                    return min(max(k, G.MIN_ALLOWED_FAILED_RUNS), n)
                tail += term
            return min(G.MIN_ALLOWED_FAILED_RUNS, n)

        a = Fraction(1, 100)
        for p in (Fraction(0), Fraction(1, 100), Fraction(1, 20), Fraction(36, 238), Fraction(1, 2), Fraction(99, 100), Fraction(1)):
            for n in list(range(1, 61)) + [1030]:
                self.assertEqual(G.run_failure_allowance(n, float(p), 0.01), exact(n, p, a), f"n={n} p={p}")
        # A canary of 5,000 runs: no overflow, and the bound sits where the normal approximation puts the 99th percentile.
        n, p = 5000, 36 / 238
        k = G.run_failure_allowance(n, p)
        mean, sd = n * p, math.sqrt(n * p * (1 - p))
        self.assertLess(abs(k - (mean + 2.326 * sd)), 3, f"k={k}")


class RecordedCanary(unittest.TestCase):
    """The verify-tools legs of Nov 25, as GitHub's API returned them: superci's canary against Blacksmith's day before."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "fixtures", "verify-tools-canary.json")) as fh:
            cls.rec = json.load(fh)
        cls.S = [o for o in (G.is_obs(j, {}) for j in cls.rec["superci"]) if o]
        cls.B = [o for o in (G.is_obs(j, {}) for j in cls.rec["blacksmith"]) if o]

    def test_the_recorded_canary_fails_on_wall_and_queue_wait_as_measured(self):
        rows = rows_by_name(G.evaluate_job(self.S, self.B, 625.0, [22.0] * len(self.S)))
        for name in ("wall p50", "queue wait p50", "queue wait p90", "unexplained p50 (timeline)"):
            self.assertEqual(rows[name].status, G.FAIL, name)
        # the window has 10 superci runs: wall p90 is over 1.1 x Blacksmith's (107 s vs 56 s) but NOISE, a p90 of under CANARY_P90_RUNS runs being no tail (the canary never acted on it)
        self.assertEqual(rows["wall p90"].status, G.NOISE, rows["wall p90"])
        self.assertIn("under 20 each", rows["wall p90"].note)
        self.assertEqual(G.canary_verdict(list(rows.values()), {}), [f"{r.name}: {r.value} vs {r.threshold}" for r in (rows["wall p50"], rows["queue wait p50"])], "the verdict is what it was")
        self.assertEqual(rows["n (superci runs)"].status, G.PASS)
        self.assertGreater(T.q([o.wall for o in self.S], 50), 2 * T.q([o.wall for o in self.B], 50))

    def test_the_same_legs_at_a_third_of_the_time_pass(self):
        fast = [G.dataclasses.replace(o, wall=o.wall / 3, queue=None if o.queue is None else o.queue / 20) for o in self.S]
        rows = rows_by_name(G.evaluate_job(fast, self.B, 625.0, [0.4] * len(fast)))
        self.assertEqual({n: r.status for n, r in rows.items()}, {n: G.PASS for n in rows}, [r for r in rows.values() if r.status != G.PASS])

    def test_a_rerun_attempt_is_an_observation_without_a_queue_wait(self):
        reruns = [j for j in self.rec["blacksmith"] if (j["run_attempt"] or 1) > 1 and j["conclusion"] in G.OUTCOMES]
        self.assertTrue(reruns)
        self.assertEqual({(o.attempt > 1, o.queue is None) for o in self.B if o.attempt > 1}, {(True, True)})
        outcomes = [j for j in self.rec["blacksmith"] if j["conclusion"] in G.OUTCOMES and j.get("started_at") and j.get("completed_at")]
        cancelled = [j for j in self.rec["blacksmith"] if j["conclusion"] == "cancelled" and j.get("completed_at")]
        self.assertTrue(cancelled, "the recording holds cancelled jobs")
        self.assertEqual(len(self.B), len(outcomes) + len(cancelled))
        self.assertEqual(sum(1 for o in self.B if o.cancelled), len(cancelled))

    def test_the_fleet_comes_from_the_runner_group_and_labels(self):
        self.assertEqual({o.fleet for o in self.S}, {"superci"})
        self.assertEqual({o.fleet for o in self.B}, {"blacksmith"})


class Canary(unittest.TestCase):
    QUIET = {n: "OK" for n in G.ROLLBACK_ALARMS}

    def test_canary_4b_at_its_rollback_keeps_test_go(self):
        """16:19Z Nov 26: test-go at parity on every row, while Blacksmith and the organization's other runners held GitHub's
        registration cap at 5.03-5.26/s and GitHub refused two of superci's registrations. The cause is the organization's."""
        rows = list(judge(Gate1().good()).values())
        alarms = {**self.QUIET, "superci-pull-registration-refusals": "ALARM", "superci-pull-registration-errors": "OK"}
        self.assertEqual(G.canary_verdict(rows, alarms), [])

    def test_a_job_slower_than_blacksmith_rolls_back(self):
        rows = list(judge(fleet(spread_around(140, 2, 20), spread_around(1, 0.2, 20))).values())
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(rows, self.QUIET)], ["wall p50", "wall p90"])

    def test_a_queue_wait_past_blacksmiths_rolls_back(self):
        rows = list(judge(fleet(spread_around(80, 2, 20), spread_around(30, 1, 20))).values())
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(rows, self.QUIET)], ["queue wait p50", "queue wait p90"])

    def test_one_slow_job_among_few_sends_nothing_back(self):
        rows = list(judge(fleet([80.0] * 5 + [200.0], [1.0] * 6)).values())
        self.assertEqual(rows_by_name(rows)["wall p90"].status, G.NOISE, "6 runs: no tail to test")
        self.assertEqual(G.canary_verdict(rows, self.QUIET), [])

    def test_no_blacksmith_runs_to_compare_sends_nothing_back(self):
        rows = list(judge(fleet(spread_around(80, 2, 20), spread_around(1, 0.2, 20)), base=[]).values())
        self.assertEqual(rows_by_name(rows)["wall p50"].status, G.FAIL)
        self.assertEqual(G.canary_verdict(rows, self.QUIET), [])

    def test_every_harm_alarm_rolls_back(self):
        rows = list(judge(Gate1().good()).values())
        for name in G.ROLLBACK_ALARMS:  # these stop every set: whatever set the job ran on, or none yet
            for sets in ((), ["superci-4cpu"]):
                self.assertEqual(G.canary_verdict(rows, {**self.QUIET, name: "ALARM"}, sets), [f"{name} in ALARM"])
        for alarm in G.SET_ROLLBACK_ALARMS:  # these are one set's: they send back the jobs that ran on it
            self.assertEqual(G.canary_verdict(rows, {alarm + "-4cpu": "ALARM"}, ["superci-4cpu"]), [f"{alarm}-4cpu in ALARM"])

    def test_speed_rows_wait_for_n_but_failures_count_from_the_first_run(self):
        slow = list(judge(fleet([140.0, 141.0], [1.0, 1.0])).values())
        self.assertEqual(G.canary_verdict(slow, self.QUIET), [])
        failing = list(judge(fleet([80.0, 81.0], [1.0, 1.0], ok=False)).values())
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(failing, self.QUIET)], ["failures (superci)"])

    def test_noise_asks_for_runs_and_rolls_nothing_back(self):
        rows = [G.Row("n (superci runs)", "6", ">= 5", G.PASS), G.Row("wall p90", "50 s", "<= 51 s", G.NOISE)]
        self.assertEqual(G.canary_verdict(rows, self.QUIET), [])

    def test_alarms_sh_creates_every_rollback_alarm(self):
        with open(os.path.join(HERE, "..", "..", "deploy", "alarms.sh")) as fh:
            made = {f"superci-pull-{line.split()[1]}" for line in fh if line.startswith(("alarm ", "math "))}
        self.assertLessEqual(set(G.ROLLBACK_ALARMS), made)
        self.assertNotIn("superci-pull-registration-refusals", G.ROLLBACK_ALARMS)


class CanaryPerSet(unittest.TestCase):
    """Nov 27 17:43Z: test-go's canary (superci-4cpu) was rolled back on the listener-wide oldest-job-wait, which superci-8cpu's
    cold machine (ci-cache-warm's net-tools, 250 s) had tripped. A canary judges the alarms of the sets it ran on."""
    QUIET = {n: "OK" for n in G.ROLLBACK_ALARMS}

    def rows(self):
        return list(judge(Gate1().good()).values())

    def test_another_sets_wait_and_the_global_wait_keep_a_canary_that_ran_on_4cpu(self):
        alarms = {**self.QUIET, "superci-pull-oldest-job-wait": "ALARM", "superci-pull-oldest-job-wait-8cpu": "ALARM", "superci-pull-jobs-stalled": "ALARM",
                  "superci-pull-jobs-stalled-8cpu": "ALARM", "superci-pull-oldest-job-wait-4cpu": "OK", "superci-pull-jobs-stalled-4cpu": "OK"}
        self.assertEqual(G.canary_verdict(self.rows(), alarms, ["superci-4cpu"]), [])

    def test_its_own_sets_alarm_rolls_it_back_and_names_the_set(self):
        for alarm in ("oldest-job-wait", "jobs-stalled"):
            alarms = {**self.QUIET, f"superci-pull-{alarm}-4cpu": "ALARM", f"superci-pull-{alarm}-8cpu": "ALARM"}
            self.assertEqual(G.canary_verdict(self.rows(), alarms, ["superci-4cpu"]), [f"superci-pull-{alarm}-4cpu in ALARM"])

    def test_a_canary_on_two_sets_rolls_back_on_either(self):
        alarms = {**self.QUIET, "superci-pull-oldest-job-wait-8cpu": "ALARM", "superci-pull-jobs-stalled-16cpu": "ALARM"}
        self.assertEqual(G.canary_verdict(self.rows(), alarms, ["superci-4cpu", "superci-8cpu"]), ["superci-pull-oldest-job-wait-8cpu in ALARM"])

    def test_a_set_whose_own_alarm_does_not_exist_is_judged_on_the_listener_wide_one(self):
        wide = {**self.QUIET, "superci-pull-oldest-job-wait": "ALARM"}
        for why, sets in (("alarms.sh not yet run, no per-set alarm in the answer", ["superci-4cpu"]), ("a split set alarms.sh makes none for", ["superci-4cpu-2"]),
                          ("no set known", [])):
            self.assertEqual(G.canary_verdict(self.rows(), wide, sets), ["superci-pull-oldest-job-wait in ALARM"], why)
        stalled = {**self.QUIET, "superci-pull-jobs-stalled": "ALARM"}
        self.assertEqual(G.canary_verdict(self.rows(), stalled, ["superci-4cpu"]), ["superci-pull-jobs-stalled in ALARM"])

    def test_a_split_set_beside_a_sized_one_is_judged_on_each_ones_own_alarm_and_the_reason_is_not_repeated(self):
        alarms = {**self.QUIET, "superci-pull-oldest-job-wait": "ALARM", "superci-pull-oldest-job-wait-4cpu": "OK", "superci-pull-jobs-stalled-4cpu": "OK"}
        self.assertEqual(G.canary_verdict(self.rows(), alarms, ["superci-4cpu", "superci-4cpu-2", "superci-4cpu-3"]), ["superci-pull-oldest-job-wait in ALARM"])

    def test_a_set_whose_own_alarm_exists_and_is_ok_ignores_the_listener_wide_one(self):
        alarms = {**self.QUIET, "superci-pull-oldest-job-wait": "ALARM", "superci-pull-oldest-job-wait-4cpu": "OK", "superci-pull-jobs-stalled-4cpu": "OK"}
        self.assertEqual(G.canary_verdict(self.rows(), alarms, ["superci-4cpu"]), [])

    def test_the_line_says_which_alarm_each_set_was_judged_on(self):
        alarms = {"superci-pull-oldest-job-wait-4cpu": "OK", "superci-pull-jobs-stalled-4cpu": "OK"}
        self.assertEqual(G.judged_on(alarms, ["superci-4cpu", "superci-4cpu-2"]),
                         "superci-4cpu by superci-pull-oldest-job-wait-4cpu, superci-pull-jobs-stalled-4cpu; "
                         "superci-4cpu-2 by superci-pull-oldest-job-wait (no per-set alarm), superci-pull-jobs-stalled (no per-set alarm)")
        self.assertEqual(G.judged_on({}, []), "no set known by superci-pull-oldest-job-wait (no per-set alarm), superci-pull-jobs-stalled (no per-set alarm)")

    def test_listener_down_and_spend_capped_roll_back_whatever_the_set(self):
        for name in ("superci-pull-listener-down", "superci-pull-spend-capped"):
            for sets in ([], ["superci-4cpu"], ["superci-32cpu"]):
                self.assertEqual(G.canary_verdict(self.rows(), {**self.QUIET, name: "ALARM"}, sets), [f"{name} in ALARM"])

    def test_the_sets_are_the_records_sets_else_the_label_blacksmith_ran_it_under_else_none(self):
        rec = lambda s: G.synth_job(dict(record("r", 1, 10), set=s, labels=[]))
        self.assertEqual(G.job_sets([rec("superci-4cpu"), rec("superci-4cpu"), rec("superci-8cpu")], []), ["superci-4cpu", "superci-8cpu"])
        blacksmith = [dict(gh_job(1, 1, 1, "success", 1.0, 2.0, 3.0, fleet="blacksmith"))]
        self.assertEqual(G.job_sets([], blacksmith), ["superci-4cpu"])
        self.assertEqual(G.job_sets([rec("superci-8cpu")], blacksmith), ["superci-8cpu"], "a record outranks the label")
        self.assertEqual(G.job_sets([], []), [])
        self.assertEqual(G.job_sets([], [{"labels": ["ubuntu-latest"]}]), [])


def scale(**kw):
    base = dict(replayed=100, completed=100, stranded=[], lost=0, waits=spread_around(3, 1, 100), window_use=[(1000.0, 400.0), (1060.0, 700.0)], org_known=[1.0, 1.0],
                claims={f"i-{n}" for n in range(10)}, issued=collections.Counter({f"i-{n}": 1 for n in range(10)}), claim_taken=collections.Counter({f"i-{n}": 1 for n in range(10)}),
                claim_refused=0, launched=["spot"] * 19 + ["on-demand"], orphans=[(2000.0, 0.0)], orphans_due=1990.0, lo=1000.0, hi=1060.0,
                alarms={"superci-pull-orphans": "OK", "superci-pull-jobs-stalled": "OK"}, queuewait_samples=100.0)
    base.update(kw)
    return G.Scale(**base)


def judge_scale(**kw):
    return rows_by_name(G.evaluate_scale(scale(**kw)))


class Cost(unittest.TestCase):
    def test_aws_spend_a_job_beside_blacksmiths_for_the_same_vcpus(self):
        recs = [{"set": "superci-8cpu", "usd": 0.04, "busy_usd": 0.02, "wall_ms": 50000}, {"set": "superci-8cpu", "usd": 0.06, "busy_usd": 0.03, "wall_ms": 50000},
                {"set": "superci-4cpu", "usd": 0.05, "busy_usd": 0.01, "wall_ms": 90000}, {"set": "superci-8cpu", "usd": None, "wall_ms": 1}, {"set": "superci-8cpu", "usd": 1.0},
                # a record from before busy_usd was written: in the whole-life mean only
                {"set": "superci-4cpu", "usd": 0.07, "wall_ms": 60000}]
        bs = [{"labels": ["blacksmith-8vcpu-ubuntu-2404"], "started_at": "2026-11-27T10:00:00Z", "completed_at": "2026-11-27T10:00:59Z"},
              {"labels": ["blacksmith-8vcpu-ubuntu-2404"], "started_at": "2026-11-27T10:00:00Z", "completed_at": "2026-11-27T10:01:01Z"},
              {"labels": ["ubuntu-latest"], "started_at": "2026-11-27T10:00:00Z", "completed_at": "2026-11-27T10:09:00Z"},
              # skipped or cancelled before it ran: 0 s, no minute billed, not a job Blacksmith charged for
              {"labels": ["blacksmith-8vcpu-ubuntu-2404"], "started_at": "2026-11-27T10:00:00Z", "completed_at": "2026-11-27T10:00:00Z", "conclusion": "skipped"},
              # cancelled after it ran 2 min 30 s: Blacksmith billed its 3 minutes
              {"labels": ["blacksmith-8vcpu-ubuntu-2404"], "started_at": "2026-11-27T10:00:00Z", "completed_at": "2026-11-27T10:02:30Z", "conclusion": "cancelled"}]
        lines = G.cost_lines(recs, bs)
        # 8 vCPU billed: 1 min ($0.016), 2 min ($0.032) and the cancelled job's 3 ($0.048): $0.032 a job; AWS busy $0.025, whole life $0.05
        self.assertEqual(lines, ["cost superci-4cpu: AWS busy $0.0100 a job (n=1), whole life $0.0600 (n=2), Blacksmith 4vcpu: no billed job",
                                 "cost superci-8cpu: AWS busy $0.0250 a job (n=2), whole life $0.0500 (n=2), Blacksmith 8vcpu $0.0320 (n=3): AWS busy 0.78x, whole life 1.56x"])


class WindowCost(unittest.TestCase):
    def test_the_whole_spend_over_the_jobs_served_beside_blacksmiths_bill_for_them(self):
        recs = [{"set": "superci-8cpu", "wall_ms": 50_000}, {"set": "superci-8cpu", "wall_ms": 70_000}, {"set": "superci-4cpu", "wall_ms": 30_000},
                {"set": "superci-8cpu", "wall_ms": 0}, {"wall_ms": 10_000}]
        # Blacksmith: 1 min x 8 + 2 min x 8 + 1 min x 4 = 28 vCPU-minutes x $0.002 = $0.056
        self.assertEqual(G.window_cost_line((3.0, 24, 24), 2.0, recs), "cost of the window (2.00 h): superci $3.00 for 3 jobs, $1.0000 a job;"
                         " Blacksmith $0.06 for the same jobs, $0.0187 a job: AWS 53.57x")
        self.assertIn("[20 of 24 five-minute spend points", G.window_cost_line((3.0, 20, 24), 2.0, recs))
        self.assertEqual(G.window_cost_line(None, 1.0, recs), "cost of the window: no spend metric over its 1.00 h")
        self.assertEqual(G.window_cost_line((2.0, 12, 12), 1.0, []), "cost of the window: no job served over its 1.00 h")

    def test_the_spend_is_the_mean_rate_over_the_windows_own_hours(self):
        # a 3-minute window with one bucket at $60/h is $3, not five minutes' $5
        self.assertEqual(G.spend_over([(0.0, 60.0)], 0.0, 180.0), (3.0, 1, 1))
        # a missing bucket reads as the mean rate, and is counted as missing
        usd, found, expected = G.spend_over([(0.0, 30.0), (600.0, 90.0)], 0.0, 900.0)
        self.assertEqual((round(usd, 6), found, expected), (15.0, 2, 3))
        self.assertIsNone(G.spend_over([], 0.0, 900.0))


class Gate2(unittest.TestCase):
    def test_a_clean_replay_passes_every_row(self):
        rows = judge_scale()
        self.assertEqual({n: r.status for n, r in rows.items()}, {n: G.PASS for n in rows})
        self.assertEqual(len(rows), 9)

    def with_dispatched(self, **kw):
        """A window of dispatch machines alone: claimed when handed their one job, never registered. The field is set after
        construction, so this test runs (and fails at its assertion) on a Scale that does not know it."""
        disp = kw.pop("dispatched_machines")
        s = scale(**kw)
        s.dispatched_machines = disp
        return rows_by_name(G.evaluate_scale(s))["one runner per machine"]

    def test_dispatched_machines_stand_for_registrations(self):
        ids = {f"i-d{n}" for n in range(8)}
        row = self.with_dispatched(claims=ids, issued=collections.Counter(), claim_taken=collections.Counter(), dispatched_machines=collections.Counter({i: 1 for i in ids}))
        self.assertEqual(row.status, G.PASS, row)
        both = ids | {f"i-{n}" for n in range(10)}
        row = self.with_dispatched(claims=both, dispatched_machines=collections.Counter({i: 1 for i in ids}))
        self.assertEqual(row.status, G.PASS, row)

    def test_a_machine_handed_two_jobs_or_handed_one_unclaimed_fails(self):
        ids = {f"i-d{n}" for n in range(8)}
        twice = collections.Counter({i: 1 for i in ids}) + collections.Counter({"i-d0": 1})
        row = self.with_dispatched(claims=ids, issued=collections.Counter(), claim_taken=collections.Counter(), dispatched_machines=twice)
        self.assertEqual(row.status, G.FAIL)
        self.assertIn("i-d0", row.note)
        row = self.with_dispatched(claims=ids - {"i-d1"}, issued=collections.Counter(), claim_taken=collections.Counter(), dispatched_machines=collections.Counter({i: 1 for i in ids}))
        self.assertEqual(row.status, G.FAIL, "a machine handed a job with no claim")
        self.assertIn("i-d1", row.note)

    def test_a_dispatch_machine_spent_after_its_claim_is_the_fence_working(self):
        # the dispatcher claims a machine when it pairs it, and a JOB send that fails or a reclaim before the hand-off spends
        # it: a claim, no jit.claim (only a grant writes one) and no record
        ids = {f"i-d{n}" for n in range(8)}
        row = self.with_dispatched(claims=ids | {"i-spent"}, issued=collections.Counter(), claim_taken=collections.Counter(), dispatched_machines=collections.Counter({i: 1 for i in ids}))
        self.assertEqual(row.status, G.PASS, row)
        self.assertIn("1 dispatch machine(s) spent after their claim", row.note)
        # a grant's claim (jit.claim taken) that registered nothing still fails
        row = self.with_dispatched(claims=ids | {"i-g"}, issued=collections.Counter(), claim_taken=collections.Counter({"i-g": 1}), dispatched_machines=collections.Counter({i: 1 for i in ids}))
        self.assertEqual(row.status, G.FAIL)
        self.assertIn("granted, not registered ['i-g']", row.note)

    def test_handed_machines_counts_dispatched_records_by_their_handed_time(self):
        rec = lambda inst, start, dispatch=True: {"inst": inst, "dispatch": dispatch, "start_time": start}
        recs = [rec("i-a", "2026-11-27T23:59:00Z"), rec("i-a", "2026-11-28T00:05:00Z"), rec("i-b", "2026-11-28T00:20:00Z"),
                rec("i-c", "2026-11-28T00:01:00Z", dispatch=False), {"inst": "i-d", "dispatch": True}, rec("", "2026-11-28T00:01:00Z")]
        got = G.handed_machines(recs, T.ts("2026-11-27T23:58:00Z"), T.ts("2026-11-28T00:10:00Z"))
        self.assertEqual(got, collections.Counter({"i-a": 2}), "only dispatched records with a machine, handed inside the window")

    def test_completion_needs_every_replayed_job_and_none_lost_with_a_machine(self):
        self.assertEqual(judge_scale(completed=99, stranded=[("j", "failure")])["completion"].status, G.FAIL)
        self.assertEqual(judge_scale(lost=1)["completion"].status, G.FAIL)
        self.assertEqual(judge_scale(replayed=0, completed=0)["completion"].status, G.FAIL)

    def test_queue_wait_p50_and_p90_against_the_blacksmith_reference(self):
        self.assertEqual(judge_scale(waits=[7.0] * 100)["queue wait p50"].status, G.FAIL)
        self.assertEqual(judge_scale(waits=[1.0] * 85 + [11.0] * 15)["queue wait p90"].status, G.FAIL)
        self.assertEqual(judge_scale(waits=[1.0] * 85 + [9.0] * 15)["queue wait p90"].status, G.PASS)
        self.assertEqual(judge_scale(waits=[])["queue wait p50"].status, G.FAIL)

    def test_registrations_stay_under_eighty_percent_of_the_cap_in_every_window(self):
        self.assertEqual(judge_scale(window_use=[(1000.0, 1200.0), (1060.0, 100.0)])["org registrations per 5 min"].status, G.PASS)
        row = judge_scale(window_use=[(1000.0, 400.0), (1060.0, 1201.0)])["org registrations per 5 min"]
        self.assertEqual(row.status, G.FAIL)
        self.assertIn("1201", row.value)
        self.assertEqual(judge_scale(org_known=[1.0, 0.0])["org registrations per 5 min"].status, G.FAIL)
        self.assertEqual(judge_scale(window_use=[])["org registrations per 5 min"].status, G.FAIL)

    def test_one_runner_per_machine(self):
        key = "one runner per machine"
        # a claim no grant wrote a jit.claim for is the dispatcher's, of a machine it spent before a hand-off
        self.assertEqual(judge_scale(claims={f"i-{n}" for n in range(11)})[key].status, G.PASS)
        self.assertEqual(judge_scale(claims={f"i-{n}" for n in range(11)}, claim_taken=collections.Counter({f"i-{n}": 1 for n in range(11)}))[key].status, G.FAIL)
        self.assertIn("granted, not registered ['i-10']", judge_scale(claims={f"i-{n}" for n in range(11)}, claim_taken=collections.Counter({f"i-{n}": 1 for n in range(11)}))[key].note)
        self.assertEqual(judge_scale(issued=collections.Counter({**{f"i-{n}": 1 for n in range(9)}}))[key].status, G.FAIL)
        twice = collections.Counter({f"i-{n}": 1 for n in range(10)})
        twice["i-3"] = 2
        self.assertEqual(judge_scale(issued=twice)[key].status, G.FAIL)
        taken_twice = collections.Counter({f"i-{n}": 1 for n in range(10)})
        taken_twice["i-4"] = 2
        self.assertEqual(judge_scale(claim_taken=taken_twice)[key].status, G.FAIL)
        self.assertEqual(judge_scale(claim_refused=2)[key].status, G.PASS, "a refused duplicate grant is the fence working")
        self.assertEqual(judge_scale(claims=set(), issued=collections.Counter())[key].status, G.FAIL, "no claims at all proves nothing")

    def test_orphans_ten_minutes_after(self):
        self.assertEqual(judge_scale(orphans=[(2000.0, 0.0), (2060.0, 2.0)])["orphans 10 min after"].status, G.FAIL)
        none_yet = judge_scale(orphans=[])["orphans 10 min after"]
        self.assertEqual(none_yet.status, G.FAIL)
        self.assertIn("no Orphans datapoint", none_yet.note)

    def test_on_demand_share_at_most_ten_percent(self):
        self.assertEqual(judge_scale(launched=["spot"] * 9 + ["on-demand"])["on-demand share"].status, G.PASS)
        self.assertEqual(judge_scale(launched=["spot"] * 8 + ["on-demand"] * 2)["on-demand share"].status, G.FAIL)
        self.assertEqual(judge_scale(launched=[])["on-demand share"].status, G.FAIL)

    def test_an_on_demand_first_type_is_outside_the_share(self):
        row = judge_scale(launched=["spot"] * 9 + ["fast"] * 80 + ["on-demand"])["on-demand share"]
        self.assertEqual(row.status, G.PASS, row)
        self.assertEqual(judge_scale(launched=["fast"] * 8 + ["on-demand"] * 2)["on-demand share"].status, G.FAIL)

    def test_the_share_is_of_the_launches_it_bounds(self):
        # 80 launches of on_demand sizes (fast) do not dilute the others' share: 2 of their 10 is 20%
        row = judge_scale(launched=["spot"] * 8 + ["fast"] * 80 + ["on-demand"] * 2)["on-demand share"]
        self.assertEqual(row.status, G.FAIL, row)
        self.assertIn("2 of 10", row.value)
        row = judge_scale(launched=["fast"] * 40)["on-demand share"]
        self.assertEqual(row.status, G.PASS, row)
        self.assertIn("40 of an on_demand", row.note)

    def test_no_alarm_in_alarm_at_the_end(self):
        firing = judge_scale(alarms={"superci-pull-orphans": "ALARM", "superci-pull-jobs-stalled": "OK"})["alarms at the end"]
        self.assertEqual(firing.status, G.FAIL)
        self.assertIn("superci-pull-orphans", firing.note)
        self.assertEqual(judge_scale(alarms={"a": "INSUFFICIENT_DATA"})["alarms at the end"].status, G.PASS)
        self.assertEqual(judge_scale(alarms={})["alarms at the end"].status, G.FAIL)

    def test_queue_wait_must_be_published(self):
        self.assertEqual(judge_scale(queuewait_samples=0.0)["QueueWait published"].status, G.FAIL)
        self.assertEqual(judge_scale(queuewait_samples=None)["QueueWait published"].status, G.FAIL)


class AlarmHistory(unittest.TestCase):
    def test_state_at_a_past_time_is_the_last_update_not_after_it(self):
        def run(args_by_cmd, at, now=10_000.0):
            def fake(profile, *args):
                if args[1] == "describe-alarms":
                    return {"MetricAlarms": [{"AlarmName": "superci-pull-x", "StateValue": "OK"}]}
                return {"AlarmHistoryItems": args_by_cmd}
            old, G.T.aws = G.T.aws, fake
            try:
                return G.alarm_states("p", at, now)
            finally:
                G.T.aws = old
        hist = [{"Timestamp": T.iso(100), "HistoryData": json.dumps({"oldState": {"stateValue": "OK"}, "newState": {"stateValue": "ALARM"}})},
                {"Timestamp": T.iso(500), "HistoryData": json.dumps({"oldState": {"stateValue": "ALARM"}, "newState": {"stateValue": "OK"}})}]
        self.assertEqual(run(hist, 300), {"superci-pull-x": "ALARM"})
        self.assertEqual(run(hist, 600), {"superci-pull-x": "OK"})
        self.assertEqual(run(hist, 50), {"superci-pull-x": "OK"}, "before the first update it was that update's old state")


def rest(created, started, completed, labels, conclusion="success", name="test-go", run=1):
    return {"id": run * 1000 + int(created), "run_id": run, "name": name, "labels": labels, "conclusion": conclusion, "status": "completed",
            "created_at": T.iso(created), "started_at": T.iso(started) if started else None, "completed_at": T.iso(completed) if completed else None}


class Trace(unittest.TestCase):
    T0 = T.ts("2026-11-25T14:00:00Z")

    def test_linux_jobs_become_legs_on_a_superci_label_and_the_rest_are_counted(self):
        jobs = [rest(self.T0 + 5, self.T0 + 8, self.T0 + 68, ["blacksmith-4vcpu-ubuntu-2404"]),
                rest(self.T0 + 70, self.T0 + 71, self.T0 + 99, ["superci-2cpu"]),
                rest(self.T0 + 80, self.T0 + 81, self.T0 + 90, ["blacksmith-4vcpu-ubuntu-2404-arm"]),
                rest(self.T0 + 81, self.T0 + 82, self.T0 + 90, ["blacksmith-64vcpu-ubuntu-2404"]),
                rest(self.T0 + 85, self.T0 + 86, self.T0 + 90, ["macos-14"]),
                rest(self.T0 + 90, None, self.T0 + 91, ["blacksmith-4vcpu-ubuntu-2404"], conclusion="skipped"),
                rest(self.T0 - 5, self.T0 - 4, self.T0 + 30, ["blacksmith-4vcpu-ubuntu-2404"]),
                rest(self.T0 + 3600, self.T0 + 3601, self.T0 + 3700, ["blacksmith-4vcpu-ubuntu-2404"])]
        trace = G.build_trace(jobs, self.T0, 1, 60)
        self.assertEqual([(l["t"], l["label"], l["duration_s"]) for l in trace["jobs"]], [(5.0, "superci-4cpu", 60.0), (70.0, "superci-2cpu", 28.0)])
        self.assertEqual(sum(trace["dropped"].values()), 4)
        self.assertEqual(trace["start"], "2026-11-25T14:00:00Z")
        self.assertEqual(trace["bucket_s"], 60)

    def test_the_bench_drives_the_trace_bucket_by_bucket(self):
        legs = [{"t": 5.0, "label": "superci-4cpu", "duration_s": 60.0, "name": "a", "run": 1}, {"t": 12.0, "label": "superci-4cpu", "duration_s": 5000.0, "name": "b", "run": 1},
                {"t": 70.0, "label": "superci-2cpu", "duration_s": 28.0, "name": "c", "run": 2}] + [
            {"t": 130.0 + i * 0.1, "label": "superci-8cpu", "duration_s": 10.0, "name": "d", "run": 3} for i in range(300)]
        trace = {"version": 1, "start": "x", "hours": 1, "bucket_s": 60, "jobs": legs}
        bench = os.path.join(HERE, "..", "..", "bench", "workflow.py")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "trace.json")
            with open(path, "w") as fh:
                json.dump(trace, fh)
            sched = subprocess.run([sys.executable, "-I", bench, "--schedule", path], capture_output=True, text=True, check=True).stdout.split("\n")
            self.assertEqual(sched[:3], ["0 0 2", "1 60 1", "2 120 300"])
            wf = lambda i: subprocess.run([sys.executable, "-I", bench, "--trace", path, "ci/superci-load-pull-t", str(i), "900"], capture_output=True, text=True, check=True).stdout
            first = wf(0)
            self.assertIn("runs-on: superci-4cpu", first)
            self.assertIn("{i: 1, d: 60}, {i: 2, d: 900}", first, "a sleep is the real duration, capped")
            self.assertIn("branches: [ci/superci-load-pull-t]", first)
            big = wf(2)
            self.assertIn("cpu8_1:", big)
            self.assertIn("cpu8_2:", big, "a matrix holds at most 256 legs")
            self.assertEqual(big.count("{i: "), 300)


def gh_job(jid, run, attempt, conclusion, created, started, completed, fleet="superci", name="verify-tools", sha="s", branch="ci/load-1"):
    """A job as GitHub's REST API returns it."""
    j = {"id": jid, "run_id": run, "run_attempt": attempt, "name": name, "conclusion": conclusion, "status": "completed", "head_sha": sha, "head_branch": branch,
         "created_at": T.iso(created), "started_at": T.iso(started) if started else None, "completed_at": T.iso(completed) if completed else None}
    if fleet == "superci":
        j.update(runner_group_name="superci-pull", runner_name="superci-i-1", labels=["superci-4cpu"])
    else:
        j.update(runner_group_name="Default", runner_name="blacksmith-4vcpu-ubuntu-2404-abc", labels=["blacksmith-4vcpu-ubuntu-2404"])
    return j


class Excuses(unittest.TestCase):
    def test_superci_failures_on_main_do_not_excuse_each_other(self):
        legs = [(r, leg) for r in range(5) for leg in range(2)]
        failing = {(0, 0), (0, 1), (1, 0)}
        S = [obs(80 + leg, 1.0, ok=(r, leg) not in failing, run=100 + r, sha="m", branch="main") for r, leg in legs]
        B20 = fleet(spread_around(100, 10, 20), spread_around(3, 1, 20), fleet="blacksmith")
        rows = G.evaluate_job(S, B20, 200.0, [0.5] * 10)
        by = rows_by_name(rows)
        self.assertEqual(by["failures (superci)"].value, "2 of 5 (3 legs)")
        self.assertEqual(by["failures (superci)"].status, G.FAIL)
        self.assertEqual({n: r.status for n, r in by.items() if n != "failures (superci)"}, {n: G.PASS for n in by if n != "failures (superci)"}, "only the failures row is red")
        self.assertEqual(printed(rows, "gate 1"), 1)

    def test_a_failed_superci_run_on_the_same_commit_in_another_branch_does_not_excuse_either(self):
        a, b = obs(30, ok=False, sha="s9", branch="ci/a"), obs(30, ok=False, sha="s9", branch="ci/b")
        row = judge(self.good_runs() + [a, b])["failures (superci)"]
        self.assertEqual(row.value, "2 of 12 (2 legs)")

    def good_runs(self):
        return fleet(spread_around(80, 2, 10), spread_around(1, 0.2, 10))


class Attempts(unittest.TestCase):
    T0 = 1_000_000.0

    def test_a_rerun_attempt_counts_its_failure_and_wall_time_but_not_its_queue_wait(self):
        first = G.is_obs(gh_job(1, 1, 1, "failure", self.T0, self.T0 + 2, self.T0 + 62), {})
        self.assertFalse(first.ok)
        rerun = G.is_obs(gh_job(2, 1, 2, "success", self.T0, self.T0 + 500, self.T0 + 560), {})
        self.assertIsNotNone(rerun, "a rerun's wall time is real")
        self.assertEqual((rerun.ok, rerun.attempt, rerun.wall), (True, 2, 60.0))
        self.assertIsNone(rerun.queue, "a rerun keeps its first attempt's created_at: its queue wait is not real")

    def test_queue_wait_rows_skip_a_rerun_s_missing_queue_wait_and_its_wall_time_counts(self):
        S = self.good() + [obs(500, None, attempt=2) for _ in range(3)]
        rows = judge(S, ceiling=None)
        self.assertEqual(rows["queue wait p50"].status, G.PASS)
        self.assertGreater(float(rows["wall p90"].value.split()[0]), 400.0, "the 500 s rerun is in the wall sample")
        self.assertNotEqual(rows["wall p90"].status, G.PASS)

    def good(self):
        return fleet(spread_around(80, 2, 10), spread_around(1, 0.2, 10))


class FakeGitHub:
    """GitHub's jobs listing: `filter=latest` is the newest attempt's jobs, `filter=all` every attempt's."""
    runs_jobs = {}

    def __init__(self, repo, cache):
        self.calls = 0

    def run_jobs(self, run_id, attempts="latest", fresh=False):
        jobs = FakeGitHub.runs_jobs[run_id]
        if attempts == "all":
            return list(jobs)
        top = max(j["run_attempt"] for j in jobs)
        return [j for j in jobs if j["run_attempt"] == top]


class GateJobEndToEnd(unittest.TestCase):
    """cmd_job over a canned GitHub: what it reads and what it prints."""
    now = None

    def run_gate(self, superci_runs, blacksmith_runs, extra=()):
        now = self.now = __import__("time").time()
        runs, FakeGitHub.runs_jobs = [], {}
        for i, jobs in enumerate(superci_runs + blacksmith_runs):
            rid = 1000 + i
            for j in jobs:
                j["run_id"] = rid
                shift = (now - 1800) if i < len(superci_runs) else (now - 10 * 3600)
                for k in ("created_at", "started_at", "completed_at"):
                    if j[k]:
                        j[k] = T.iso(T.ts(j[k]) - 1_000_000.0 + shift)
            FakeGitHub.runs_jobs[rid] = jobs
            runs.append({"id": rid, "created_at": jobs[0]["created_at"], "head_branch": "ci/load-1"})
        saved = (G.T.GitHub, G.runs_of, G.T.gather, G.T.build)
        G.T.GitHub, G.runs_of = FakeGitHub, lambda gh, wf, lo, hi: runs
        G.T.gather = lambda *a, **k: {}
        G.T.build = lambda j, ev: type("TL", (), {"wall": 1.0, "unexplained": 0.5})()
        try:
            with tempfile.TemporaryDirectory() as d:
                limits = os.path.join(d, "limits.tsv")
                with open(limits, "w") as fh:
                    fh.write("lint-test-backend.yml\tverify-tools\t200\tx\n")
                a = G.build_parser().parse_args(["--cache", d, "job", "verify-tools", "--branch-glob", "ci/*", "--limits", limits, "--since", T.iso(now - 7200), "--superci-source", "github", *extra])
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = a.fn(a)
                return code, buf.getvalue()
        finally:
            G.T.GitHub, G.runs_of, G.T.gather, G.T.build = saved

    def superci(self, n, **kw):
        return [[gh_job(10 * i + 1, 0, 1, "success", 1_000_000.0, 1_000_001.0, 1_000_081.0)] for i in range(n)]

    def blacksmith(self, n):
        return [[gh_job(5000 + i, 0, 1, "success", 1_000_000.0, 1_000_003.0, 1_000_103.0, fleet="blacksmith")] for i in range(n)]

    def test_a_failure_that_a_rerun_then_passed_is_counted(self):
        rerun_run = [gh_job(901, 0, 1, "failure", 1_000_000.0, 1_000_001.0, 1_000_031.0), gh_job(902, 0, 2, "success", 1_000_000.0, 1_000_400.0, 1_000_480.0)]
        code, out = self.run_gate(self.superci(5) + [rerun_run], self.blacksmith(8))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6 \(1 legs\)")

    def test_until_ends_the_superci_window_of_a_plain_job(self):
        # run_gate shifts each job's times in place, so each call gets jobs of its own
        late = lambda: [[gh_job(990 + i, 0, 1, "failure", 1_001_700.0, 1_001_701.0, 1_001_731.0)] for i in range(2)]  # created 100 s before now
        code, out = self.run_gate(self.superci(5) + late(), self.blacksmith(8))
        self.assertRegex(out, r"failures \(superci\)\s+2 of 7")
        code, out = self.run_gate(self.superci(5) + late(), self.blacksmith(8), extra=["--until", T.iso(__import__("time").time() - 600)])
        self.assertRegex(out, r"failures \(superci\)\s+0 of 5", "jobs created after --until are not superci's window")

    def test_the_jobs_of_every_attempt_are_read(self):
        seen = []
        orig = FakeGitHub.run_jobs
        FakeGitHub.run_jobs = lambda self, run_id, attempts="latest": (seen.append(attempts), orig(self, run_id, attempts))[1]
        try:
            self.run_gate(self.superci(5), self.blacksmith(2))
        finally:
            FakeGitHub.run_jobs = orig
        self.assertEqual(set(seen), {"all"})

    def test_slow_cancelled_superci_jobs_fail_the_gate_end_to_end(self):
        slow = [[gh_job(800 + i, 0, 1, "cancelled", 1_000_000.0, 1_000_001.0, 1_000_301.0)] for i in range(3)]
        code, out = self.run_gate(self.superci(5), self.blacksmith(8))
        self.assertEqual(code, 0, out)
        code, out = self.run_gate(self.superci(5) + slow, self.blacksmith(8))
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+wall p90")
        self.assertRegex(out, r"n \(superci runs\)\s+5")
        self.assertIn("superci 3 runs (3 jobs)", out)

    def test_a_superci_job_queued_and_cancelled_is_found_by_its_label_and_fails_queue_wait(self):
        waiting = []
        for i in range(3):
            j = gh_job(850 + i, 0, 1, "cancelled", 1_000_000.0, None, 1_000_120.0)
            j.update(runner_group_name=None, runner_name=None)
            waiting.append([j])
        code, out = self.run_gate(self.superci(5) + waiting, self.blacksmith(8))
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+queue wait p90")

    def test_cancelled_jobs_are_reported_per_fleet(self):
        cancelled_s = [gh_job(801, 0, 1, "cancelled", 1_000_000.0, 1_000_001.0, 1_000_011.0)]
        cancelled_b = [gh_job(802, 0, 1, "cancelled", 1_000_000.0, 1_000_003.0, 1_000_013.0, fleet="blacksmith")]
        code, out = self.run_gate(self.superci(5) + [cancelled_s], self.blacksmith(8) + [cancelled_b])
        line = next((l for l in out.splitlines() if l.strip().startswith("cancelled")), "")
        self.assertIn("superci 1 run", line, out)
        self.assertIn("blacksmith 1 run", line, out)


class TimedOutAndCancelled(unittest.TestCase):
    T0 = 1_000_000.0

    def test_timed_out_is_a_failure_with_its_wall_time_floored_at_the_ceiling(self):
        o = G.is_obs(gh_job(1, 1, 1, "timed_out", self.T0, self.T0 + 2, self.T0 + 52), {})
        self.assertIsNotNone(o, "a job GitHub timed out is an observation")
        self.assertEqual((o.ok, o.timed_out), (False, True))

    def test_a_timed_out_leg_pushes_wall_p90_over_the_ceiling_and_counts_as_a_failure(self):
        timed = [G.is_obs(gh_job(i, i, 1, "timed_out", self.T0, self.T0 + 2, self.T0 + 52), {}) for i in (1, 2)]  # two runs: the failures row counts runs, and one failed run alone never fails it
        self.assertTrue(all(timed))
        S = fleet(spread_around(80, 2, 10), spread_around(1, 0.2, 10)) + timed
        by = judge(S, ceiling=200.0)
        self.assertNotEqual(by["wall p90"].status, G.PASS, "12 runs: the over-the-margin p90 is NOISE, not a PASS")
        self.assertGreater(float(by["wall p90"].value.split()[0]), 150.0, "a 50 s timed-out leg counts at the 200 s ceiling, not at 50 s")
        self.assertEqual(by["failures (superci)"].value, "2 of 12 (2 legs)")
        self.assertEqual(by["failures (superci)"].status, G.FAIL)

    def test_without_a_ceiling_a_timed_out_leg_keeps_the_wall_time_it_ran(self):
        timed = [G.is_obs(gh_job(i, 1, 1, "timed_out", self.T0, self.T0 + 2, self.T0 + 150), {}) for i in (1, 2)]
        self.assertTrue(all(timed))
        S = fleet(spread_around(80, 2, 10), spread_around(1, 0.2, 10))
        self.assertGreater(float(judge(S + timed, ceiling=None)["wall p90"].value.split()[0]), 140.0, "the 148 s it ran, not the ceiling")
        self.assertNotEqual(judge(S + timed, ceiling=None)["wall p90"].status, G.PASS)
        self.assertEqual(judge(S, ceiling=None)["wall p90"].status, G.PASS)

    def test_cancelled_jobs_are_counted_per_fleet(self):
        cancelled = [gh_job(1, 1, 1, "cancelled", self.T0, self.T0 + 2, self.T0 + 5), gh_job(2, 1, 1, "cancelled", self.T0, self.T0 + 2, self.T0 + 5),
                     gh_job(3, 2, 1, "cancelled", self.T0, self.T0 + 2, self.T0 + 5, fleet="blacksmith")]
        self.assertEqual(G.cancelled_by_fleet(cancelled), {"superci": (1, 2), "blacksmith": (1, 1)})


def queued_cancel(jid, run, created, completed, fleet="superci", attempt=1):
    """A job GitHub cancelled in the queue, as GitHub records it: started_at equals created_at and no runner was assigned
    (measured on megpt-mono's Blacksmith jobs, Nov 25: 12 of 44 cancels, some with completed_at a second before started_at)."""
    j = gh_job(jid, run, attempt, "cancelled", created, created, completed, fleet=fleet)
    j.update(runner_group_name=None, runner_name=None)
    return j


class CancelledJobsAreLowerBounds(unittest.TestCase):
    """A superci job that was slow and then cancelled must not look fast; Blacksmith's cancels are read the same way."""
    T0 = 1_000_000.0

    def good(self):
        return fleet(spread_around(80, 2, 10), spread_around(1, 0.2, 10))

    def test_a_started_job_cancelled_is_a_wall_sample_of_the_time_it_ran_and_keeps_its_real_queue_wait(self):
        o = G.is_obs(gh_job(1, 1, 1, "cancelled", self.T0, self.T0 + 4, self.T0 + 304), {})
        self.assertEqual((o.cancelled, o.ok, o.wall, o.queue), (True, False, 300.0, 4.0))

    def test_a_job_cancelled_in_the_queue_is_a_queue_sample_of_created_to_completed_and_has_no_wall(self):
        o = G.is_obs(queued_cancel(1, 1, self.T0, self.T0 + 120), {})
        self.assertEqual((o.cancelled, o.wall, o.queue, o.fleet), (True, None, 120.0, "superci"))
        self.assertEqual(G.wall_sample([o], None), [])

    def test_a_queued_cancel_whose_completed_at_precedes_started_at_gives_no_negative_wall(self):
        j = queued_cancel(1, 1, self.T0, self.T0 - 1)
        o = G.is_obs(j, {})
        self.assertIsNone(o.wall)
        self.assertGreaterEqual(o.queue, 0.0)

    def test_a_rerun_attempt_cancelled_in_the_queue_has_no_real_queue_wait(self):
        o = G.is_obs(queued_cancel(1, 1, self.T0, self.T0 + 120, attempt=2), {})
        self.assertEqual((o.queue, o.wall), (None, None))

    def test_a_skipped_job_and_a_cancelled_one_that_never_completed_are_not_observations(self):
        self.assertIsNone(G.is_obs(gh_job(1, 1, 1, "skipped", self.T0, None, self.T0 + 1), {}))
        self.assertIsNone(G.is_obs(gh_job(2, 1, 1, "cancelled", self.T0, self.T0 + 1, None), {}))

    def test_five_fast_runs_and_slow_jobs_that_were_cancelled_fail_wall_p90(self):
        fast = fleet(spread_around(80, 2, 5), spread_around(1, 0.2, 5))
        self.assertEqual(judge(fast)["wall p90"].status, G.PASS)
        slow = [obs(300.0, 1.0, cancelled=True) for _ in range(3)]
        by = judge(fast + slow)
        self.assertEqual(by["wall p90"].status, G.FAIL, by["wall p90"])
        self.assertEqual(by["n (superci runs)"].value, "5", "a cancelled job is not a run")

    def test_cancelled_jobs_that_ran_less_than_the_bar_do_not_fail_it(self):
        S = self.good() + [obs(30.0, 1.0, cancelled=True) for _ in range(2)]
        self.assertEqual(judge(S)["wall p90"].status, G.PASS)

    def test_jobs_queued_and_cancelled_fail_queue_wait_p90(self):
        S = self.good()
        self.assertEqual(judge(S)["queue wait p90"].status, G.PASS)
        waiting = [obs(None, 120.0, cancelled=True) for _ in range(3)]
        by = judge(S + waiting)
        self.assertEqual(by["queue wait p90"].status, G.FAIL, by["queue wait p90"])
        self.assertEqual(by["wall p90"].status, G.PASS, "a job that never started has no wall time")

    def test_the_same_cancels_on_blacksmith_move_its_bar_the_same_way(self):
        slow = lambda f: [obs(300.0, 1.0, cancelled=True, fleet=f) for _ in range(8)]
        S = fleet(spread_around(80, 2, 20), spread_around(1, 0.2, 20))  # 20 runs: a p90 of fewer is NOISE
        self.assertEqual(judge(S + slow("superci"), ceiling=None)["wall p90"].status, G.FAIL)
        self.assertEqual(judge(S + slow("superci"), ceiling=None, base=B + slow("blacksmith"))["wall p90"].status, G.PASS,
                         "Blacksmith's own slow cancels raise its p90 bar, so the fleets are measured alike")

    def test_a_cancelled_job_is_never_a_failure_and_never_excuses_one(self):
        S = self.good() + [obs(300.0, 1.0, cancelled=True)]
        self.assertEqual(judge(S)["failures (superci)"].value.split()[0], "0")
        sha = "z"
        failed = obs(80.0, 1.0, ok=False, sha=sha, run=9001)
        cancelled_b = obs(300.0, 1.0, cancelled=True, fleet="blacksmith", sha=sha)
        self.assertFalse(G.excused(failed, [failed, cancelled_b]))
        by = judge(self.good() + [failed], base=B + [cancelled_b])
        self.assertEqual(by["failures (superci)"].value, "1 of 11 (1 legs)")

    def test_a_blacksmith_cancel_does_not_raise_its_failure_rate(self):
        base = B + [obs(300.0, 1.0, cancelled=True, fleet="blacksmith") for _ in range(40)]
        S = self.good() + [obs(80.0, 1.0, ok=False, run=7001), obs(80.0, 1.0, ok=False, run=7002)]
        self.assertEqual(judge(S, base=base)["failures (superci)"].status, G.FAIL)


class Flags(unittest.TestCase):
    def parse(self, *argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return G.build_parser().parse_args(list(argv))

    def test_gate_1_needs_a_branch_glob_so_the_superci_window_is_named(self):
        with self.assertRaises(SystemExit):
            self.parse("job", "verify-tools")
        self.assertEqual(self.parse("job", "verify-tools", "--branch-glob", "main").branch_glob, "main")

    def test_gate_2_needs_the_trace_so_a_push_that_never_ran_is_a_missing_job(self):
        with self.assertRaises(SystemExit):
            self.parse("scale", "--from", "2026-11-25T18:00:00Z", "--to", "2026-11-25T19:00:00Z")
        self.assertEqual(self.parse("scale", "--from", "a", "--to", "b", "--trace", "t.json").trace, "t.json")


class Gate2Completion(unittest.TestCase):
    def test_extra_jobs_do_not_hide_a_stranded_one(self):
        row = judge_scale(replayed=100, completed=100, stranded=[("extra", "failure")])["completion"]
        self.assertEqual(row.status, G.FAIL)
        self.assertIn("extra", row.note)

    def test_a_job_that_never_ran_is_named_as_missing(self):
        row = judge_scale(replayed=100, completed=95, stranded=[])["completion"]
        self.assertEqual(row.status, G.FAIL)
        self.assertIn("5 never ran", row.note)

    def test_more_jobs_completed_than_the_trace_held_is_not_complete_either(self):
        self.assertEqual(judge_scale(replayed=100, completed=101)["completion"].status, G.FAIL)


class RegistrationCoverage(unittest.TestCase):
    def test_a_minute_without_a_datapoint_fails_the_row_and_names_the_gap(self):
        row = judge_scale(lo=960.0, hi=1140.0, window_use=[(960.0, 100.0), (1080.0, 100.0)])["org registrations per 5 min"]
        self.assertEqual(row.status, G.FAIL)
        self.assertIn("1 of 3 minutes", row.note)
        self.assertIn(T.iso(1020.0), row.note)

    def test_the_first_and_last_minutes_count(self):
        late_start = judge_scale(lo=960.0, hi=1140.0, window_use=[(1020.0, 100.0), (1080.0, 100.0)])["org registrations per 5 min"]
        self.assertEqual(late_start.status, G.FAIL)
        early_stop = judge_scale(lo=960.0, hi=1140.0, window_use=[(960.0, 100.0), (1020.0, 100.0)])["org registrations per 5 min"]
        self.assertEqual(early_stop.status, G.FAIL)
        self.assertEqual(judge_scale(lo=960.0, hi=1140.0, window_use=[(960.0, 100.0), (1020.0, 100.0), (1080.0, 100.0)])["org registrations per 5 min"].status, G.PASS)


def record(job, queue_s, wall_s, conclusion="success", queued_at=1_000_000.0, name="verify-tools", branch="ci/load-1", run=7, workflow="lint-test-backend.yml"):
    """The listener's job.record event of a job: queued at queued_at, taken queue_s later, run for wall_s. wall_s None is a job no runner took."""
    started = queued_at + queue_s
    finish = started + (wall_s or 0) if wall_s is not None else queued_at + queue_s
    e = {"msg": "tl", "v": 1, "ev": "job.record", "eid": f"b.{job}", "t": finish, "set": "superci-4cpu", "run": run, "job": job, "name": name,
         "workflow_ref": f"o/r/.github/workflows/{workflow}@refs/heads/{branch}", "labels": ["superci-4cpu"], "conclusion": conclusion,
         "queue_time": T.iso(queued_at), "finish_time": T.iso(finish)}
    if wall_s is not None:
        e.update(start_time=T.iso(started), runner="superci-4cpu-i-0abc", queue_ms=int(queue_s * 1000), wall_ms=int(wall_s * 1000), partial=False)
    else:  # the listener's record of a job no runner took: it has no start, so it is partial and has no queue or wall time of its own
        e.update(partial=True)
    return e


class JobRecords(unittest.TestCase):
    def obs_of(self, e):
        return G.is_obs(G.synth_job(e), {"head_branch": G.record_branch(e), "head_sha": ""})

    def test_a_record_gives_the_queue_wait_wall_time_and_outcome_the_rest_job_would(self):
        o = self.obs_of(record("g1", 3, 81))
        self.assertEqual((o.queue, o.wall, o.ok, o.cancelled, o.fleet, o.branch, o.run_id), (3.0, 81.0, True, False, "superci", "ci/load-1", 7))
        f = self.obs_of(record("g2", 1, 30, "failure"))
        self.assertEqual((f.ok, f.timed_out, f.wall), (False, False, 30.0))

    def test_a_job_cancelled_in_the_queue_is_a_queue_lower_bound_and_one_cancelled_running_a_wall_lower_bound(self):
        q = self.obs_of(record("g3", 120, None, "cancelled"))
        self.assertEqual((q.cancelled, q.queue, q.wall, q.fleet), (True, 120.0, None, "superci"))
        r = self.obs_of(record("g4", 2, 300, "cancelled"))
        self.assertEqual((r.cancelled, r.queue, r.wall), (True, 2.0, 300.0))

    def test_the_workflow_and_branch_come_from_the_workflow_ref(self):
        e = record("g5", 1, 1, branch="gh-readonly-queue/main/pr-1-abc", workflow="superci-load.yml")
        self.assertEqual((G.record_workflow(e), G.record_branch(e)), ("superci-load.yml", "gh-readonly-queue/main/pr-1-abc"))
        self.assertEqual((G.record_workflow({}), G.record_branch({})), ("", ""))

    def test_a_redelivered_completion_is_one_job(self):
        a, b = record("g6", 1, 10), dict(record("g6", 1, 10), eid="b.again")
        saved = G.T.listener_events
        G.T.listener_events = lambda profile, lo, hi, where=None: [a, b, record("g7", 1, 10)]
        try:
            self.assertEqual([e["job"] for e in G.job_records("p", 0, 1)], ["g6", "g7"])
        finally:
            G.T.listener_events = saved

    def test_a_partial_record_has_no_times_and_is_not_counted(self):
        partial = {k: v for k, v in record("g9", 1, 10).items() if k not in ("queue_ms", "wall_ms", "start_time", "queue_time")}
        saved = G.T.listener_events
        G.T.listener_events = lambda profile, lo, hi, where=None: [dict(partial, partial=True), record("g10", 1, 10)]
        try:
            self.assertEqual([e["job"] for e in G.job_records("p", 0, 1)], ["g10"])
        finally:
            G.T.listener_events = saved

    def test_a_timeline_of_a_record_ends_where_its_runner_took_the_job(self):
        j = G.synth_job(record("g8", 3, 81))
        self.assertEqual(G.timeline_job(j)["completed_at"], j["started_at"])


class GateJobFromRecords(unittest.TestCase):
    """cmd_job reading superci's side from job.record events: GitHub is asked only about Blacksmith's runs."""

    def run_gate(self, records, blacksmith_runs, extra=(), github_runs=None, timeline=False):
        """timeline: the real T.gather and T.build run, over the records as the listener's lines; else both are stubs."""
        now = __import__("time").time()
        FakeGitHub.runs_jobs, runs = {}, []
        for i, jobs in enumerate(blacksmith_runs):
            rid = 5000 + i
            for j in jobs:
                j["run_id"] = rid
                for k in ("created_at", "started_at", "completed_at"):
                    if j[k]:
                        j[k] = T.iso(T.ts(j[k]) - 1_000_000.0 + now - (1800 if j["runner_group_name"] == "superci-pull" else 10 * 3600))
            FakeGitHub.runs_jobs[rid] = jobs
            runs.append({"id": rid, "created_at": jobs[0]["created_at"], "head_branch": "main"})
        shift = now - 1800 - 1_000_000.0
        for rid, jobs in (github_runs or {}).items():  # the REST jobs of runs the superci records name, in the records' own times
            FakeGitHub.runs_jobs[rid] = [dict(j, **{k: T.iso(T.ts(j[k]) + shift) for k in ("created_at", "started_at", "completed_at") if j.get(k)}) for j in jobs]
        records = [dict(r, t=now, **{k: T.iso(T.ts(r[k]) + shift) for k in ("queue_time", "start_time", "finish_time") if r.get(k)}) for r in records]
        listed, calls = [], []
        saved = (G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events)
        G.T.GitHub, G.runs_of = FakeGitHub, lambda gh, wf, lo, hi: (listed.append((lo, hi)), runs)[1]
        if not timeline:
            G.T.gather = lambda *a, **k: {}
            G.T.build = lambda j, ev: type("TL", (), {"wall": 1.0, "unexplained": 0.5})()
        G.T.listener_events = lambda profile, lo, hi, where=None: records
        orig = FakeGitHub.run_jobs
        FakeGitHub.run_jobs = lambda self, run_id, attempts="latest", fresh=False: (calls.append(run_id), orig(self, run_id, attempts))[1]
        try:
            with tempfile.TemporaryDirectory() as d:
                limits = os.path.join(d, "limits.tsv")
                with open(limits, "w") as fh:
                    fh.write("lint-test-backend.yml\tverify-tools\t200\tx\n")
                a = G.build_parser().parse_args(["--cache", d, "job", "verify-tools", "--branch-glob", "ci/*", "--limits", limits, "--since", T.iso(now - 7200), "--superci-source", "events", *extra])
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = a.fn(a)
                return code, buf.getvalue(), calls, listed
        finally:
            G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events = saved
            FakeGitHub.run_jobs = orig

    def blacksmith(self, n):
        return [[gh_job(5000 + i, 0, 1, "success", 1_000_000.0, 1_000_003.0, 1_000_103.0, fleet="blacksmith")] for i in range(n)]

    def test_superci_runs_are_read_from_records_and_only_blacksmiths_runs_from_github(self):
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(5)]
        code, out, calls, listed = self.run_gate(recs, self.blacksmith(8))
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"n \(superci runs\)\s+5")
        self.assertEqual(sorted(calls), [5000 + i for i in range(8)], "jobs were read for Blacksmith's runs alone")
        self.assertIn("5 jobs from the listener's job records (no GitHub call)", out)
        self.assertEqual(len(listed), 1, "one listing, of the baseline window")

    def test_a_record_of_another_workflow_branch_or_job_is_not_the_jobs(self):
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(5)] + [record("x1", 1, 999, workflow="other.yml"), record("x2", 1, 999, branch="main"), record("x3", 1, 999, name="other-job")]
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8))
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"n \(superci runs\)\s+5")

    def test_a_slow_record_and_a_failure_fail_the_rows_as_a_rest_job_would(self):
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(5)] + [record(f"s{i}", 1, 400, run=200 + i) for i in range(3)] + [record("f", 1, 20, "failure", run=300), record("f2", 1, 20, "failure", run=301)]
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8))
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+wall p90")
        self.assertRegex(out, r"FAIL\s+failures \(superci\)\s+2 of 10")

    def test_a_job_cancelled_in_the_queue_fails_queue_wait_from_its_record(self):
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(5)] + [record(f"c{i}", 120, None, "cancelled", run=400 + i) for i in range(3)]
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8))
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+queue wait p90")

    def test_a_job_cancelled_before_a_runner_took_it_is_kept_as_a_queue_lower_bound(self):
        c = record("c1", 120, None, "cancelled")
        self.assertTrue(c["partial"] and "runner" not in c, "the listener's record of such a job is partial and has no runner")
        saved = G.T.listener_events
        G.T.listener_events = lambda profile, lo, hi, where=None: [c, dict(record("c2", 5, 10, "cancelled"), partial=True, eid="b.c2"), record("g", 1, 10)]
        try:
            self.assertEqual([e["job"] for e in G.job_records("p", 0, 1)], ["c1", "g"], "a partial cancel that had a runner is a restart's, and is dropped")
        finally:
            G.T.listener_events = saved

    def test_superci_jobs_inside_a_sampled_baseline_run_are_not_counted_twice(self):
        both = [[gh_job(7000 + i, 0, 1, "success", 1_000_000.0, 1_000_001.0, 1_000_081.0) for _ in range(1)] for i in range(2)]  # superci jobs the REST listing also shows
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(5)]
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8) + both)
        self.assertRegex(out, r"superci\s+wall\s+n=5 ", out)
        self.assertRegex(out, r"superci\s+queue\s+n=5 ", out)

    def test_a_failure_that_ran_to_the_ceiling_is_a_timeout_and_pushes_wall_p90_over_it(self):
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(16)] + [record(f"t{i}", 1, 200, "failure", run=300 + i) for i in range(4)]  # ceiling 200
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8))
        self.assertRegex(out, r"wall p90\s+200\.0 s\s+<= min\(B p90 [\d.]+ x 1\.1 = [\d.]+, ceiling 200\)", out)  # NOISE here: 8 Blacksmith runs are no baseline p90

    def test_a_non_default_runner_group_still_finds_the_records(self):
        recs = [record(f"g{i}", 1, 81, run=100 + i) for i in range(5)]
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8), extra=("--superci-group", "other-group"))
        self.assertRegex(out, r"n \(superci runs\)\s+5")

    def canary(self, records, alarms, exist=("4cpu", "8cpu"), blacksmith=8, **kw):
        """`gate job --canary` over `records`, with the alarms in `alarms` in ALARM and every other OK: (exit code, the output's judged-on and canary lines).
        alarm_states answers the two listener-wide alarms and the per-set ones of the sizes in `exist`, as CloudWatch does for alarms that were made."""
        saved = G.alarm_states
        made = [*G.ROLLBACK_ALARMS, *G.SET_ROLLBACK_ALARMS, *(f"{a}-{z}" for a in G.SET_ROLLBACK_ALARMS for z in exist)]
        G.alarm_states = lambda *a, **k: {n: "ALARM" if n in alarms else "OK" for n in (*made, *alarms)}
        try:
            code, out, _, _ = self.run_gate(records, self.blacksmith(blacksmith), extra=("--canary",), **kw)
        finally:
            G.alarm_states = saved
        return code, "\n".join(l for l in out.splitlines() if l.startswith(("judged on:", "canary ")))

    def on(self, superci_set, n=5):
        return [dict(record(f"{superci_set}-{i}", 1, 81, run=100 + i), set=superci_set, labels=[superci_set]) for i in range(n)]

    def test_a_canary_that_ran_on_4cpu_is_kept_while_8cpu_waits_for_a_cold_machine(self):
        """17:43:50Z Nov 27: every test-go row passed, and superci-pull-oldest-job-wait (listener-wide) was in ALARM for 8cpu's net-tools."""
        code, line = self.canary(self.on("superci-4cpu"), {"superci-pull-oldest-job-wait", "superci-pull-oldest-job-wait-8cpu"})
        self.assertEqual((code, line.splitlines()[-1].split(":", 1)[1].split("[")[0].strip()), (0, "KEEP"), line)
        self.assertIn("superci-pull-oldest-job-wait-8cpu", line, "it still pages")

    def test_a_canary_that_ran_on_4cpu_is_rolled_back_by_4cpus_own_wait_naming_the_set(self):
        code, line = self.canary(self.on("superci-4cpu"), {"superci-pull-oldest-job-wait-4cpu", "superci-pull-oldest-job-wait-8cpu"})
        self.assertEqual(code, 3, line)
        self.assertIn("ROLL BACK (superci-pull-oldest-job-wait-4cpu in ALARM)", line)

    def test_listener_down_and_spend_capped_roll_back_a_canary_on_any_set(self):
        for name in ("superci-pull-listener-down", "superci-pull-spend-capped"):
            for sets in ("superci-4cpu", "superci-8cpu"):
                code, line = self.canary(self.on(sets), {name})
                self.assertEqual(code, 3, line)
                self.assertIn(f"ROLL BACK ({name} in ALARM)", line)

    def test_a_per_set_alarm_that_does_not_exist_falls_back_to_the_listener_wide_one(self):
        wide = {"superci-pull-oldest-job-wait"}
        # (a) the rollout window: alarms.sh has not made the per-set alarms yet
        code, line = self.canary(self.on("superci-4cpu"), wide, exist=())
        self.assertEqual(code, 3, line)
        self.assertIn("ROLL BACK (superci-pull-oldest-job-wait in ALARM)", line)
        self.assertIn("superci-4cpu by superci-pull-oldest-job-wait (no per-set alarm), superci-pull-jobs-stalled (no per-set alarm)", line)
        # (b) a split set, which alarms.sh makes no alarm for
        code, line = self.canary(self.on("superci-4cpu-2"), wide)
        self.assertEqual(code, 3, line)
        self.assertIn("judged on: superci-4cpu-2 by superci-pull-oldest-job-wait (no per-set alarm)", line)
        # (c) no set known: no superci record and no Blacksmith run in the baseline
        code, line = self.canary([], wide, blacksmith=0)
        self.assertEqual(code, 3, line)
        self.assertIn("judged on: no set known by superci-pull-oldest-job-wait (no per-set alarm)", line)

    def test_a_per_set_alarm_that_exists_is_what_the_set_is_judged_on_and_the_line_says_so(self):
        code, line = self.canary(self.on("superci-4cpu"), {"superci-pull-oldest-job-wait", "superci-pull-oldest-job-wait-8cpu"})
        self.assertEqual(code, 0, line)
        self.assertIn("judged on: superci-4cpu by superci-pull-oldest-job-wait-4cpu, superci-pull-jobs-stalled-4cpu\n", line)

    def test_with_no_record_yet_the_canary_is_judged_on_the_set_of_its_label(self):
        """No superci record: the label the job ran under on Blacksmith (blacksmith-4vcpu-ubuntu-2404) names superci-4cpu."""
        code, line = self.canary([], {"superci-pull-oldest-job-wait-8cpu"})
        self.assertEqual(code, 0, line)
        code, line = self.canary([], {"superci-pull-oldest-job-wait-4cpu"})
        self.assertEqual(code, 3, line)

    def test_the_github_source_is_still_there_for_a_window_before_the_records(self):
        a = G.build_parser().parse_args(["job", "verify-tools", "--branch-glob", "main"])
        self.assertEqual(a.superci_source, "auto")
        self.assertEqual(G.build_parser().parse_args(["job", "verify-tools", "--branch-glob", "main", "--superci-source", "github"]).superci_source, "github")


class AutoSource(unittest.TestCase):
    """auto reads the records only for a window that starts after the first one: a window from before them is never read as empty."""
    def resolve(self, flag, since, first):
        saved = G.T.insights
        G.T.insights = lambda *a, **k: [{"first": str(int(first * 1000))}] if first else []
        try:
            a = G.build_parser().parse_args(["job", "verify-tools", "--branch-glob", "main"] + (["--superci-source", flag] if flag else []))
            return G.resolve_source(a, since, 2_000_000.0)
        finally:
            G.T.insights = saved

    def test_a_window_after_the_first_record_reads_records(self):
        self.assertEqual(self.resolve(None, 1_500_000.0, 1_000_000.0), "events")

    def test_a_window_before_the_first_record_reads_github(self):
        self.assertEqual(self.resolve(None, 900_000.0, 1_000_000.0), "github")
        self.assertEqual(self.resolve(None, 1_000_030.0, 1_000_000.0), "github", "a minute of margin: a record written at the edge is not the whole window")

    def test_no_record_at_all_reads_github(self):
        self.assertEqual(self.resolve(None, 1_500_000.0, None), "github")

    def test_an_explicit_source_is_not_asked_about(self):
        saved = G.T.insights
        G.T.insights = lambda *a, **k: self.fail("auto's query ran for an explicit source")
        try:
            a = G.build_parser().parse_args(["job", "verify-tools", "--branch-glob", "main", "--superci-source", "events"])
            self.assertEqual(G.resolve_source(a, 0.0, 1.0), "events")
        finally:
            G.T.insights = saved


class GateScaleFromRecords(unittest.TestCase):
    def test_a_replay_is_judged_from_records_with_no_github_call(self):
        lo = 1_000_000.0
        recs = [record(f"g{i}", 1 + i % 3, 30, run=i, workflow="superci-load.yml", branch="ci/superci-load-pull-x", queued_at=lo + 5) for i in range(9)]
        recs.append(record("bad", 2, 30, "failure", workflow="superci-load.yml", branch="ci/superci-load-pull-x", queued_at=lo + 5))
        recs.append(record("other", 2, 30, workflow="lint-test-backend.yml", branch="ci/superci-load-pull-x", queued_at=lo + 5))
        saved = (G.T.GitHub, G.T.listener_events, G.T.insights, G.metric, G.claim_objects, G.alarm_states, G.runs_of)
        boom = lambda *a, **k: self.fail("GitHub was read")
        G.runs_of = boom
        windows = []
        G.T.listener_events = lambda profile, lo_, hi_, where=None: (windows.append((lo_, hi_)), recs if where else [])[1]
        G.T.insights = lambda *a, **k: []
        G.metric = lambda *a, **k: []
        G.claim_objects = lambda *a, **k: set()
        G.alarm_states = lambda *a, **k: {}
        try:
            with tempfile.TemporaryDirectory() as d:
                trace = os.path.join(d, "t.json")
                with open(trace, "w") as fh:
                    json.dump({"jobs": [{}] * 10}, fh)
                a = G.build_parser().parse_args(["--cache", d, "scale", "--from", T.iso(lo), "--to", T.iso(lo + 60), "--trace", trace, "--superci-source", "events"])
                s, gh = G.collect_scale(a)
        finally:
            G.T.GitHub, G.T.listener_events, G.T.insights, G.metric, G.claim_objects, G.alarm_states, G.runs_of = saved
        self.assertEqual((s.completed, gh.calls, len(s.waits)), (9, 0, 10))
        self.assertGreaterEqual(windows[0][1], lo + 60 + 7200, "records are written when jobs finish: the read runs past the replay's end")
        self.assertEqual(s.stranded, [("verify-tools", "failure")])
        self.assertEqual(sorted(s.waits)[:3], [1.0, 1.0, 1.0])


class CanaryOverResumedMachines(unittest.TestCase):
    """A canary whose window's machines were all resumed from the hibernated pool (or warm): the listener's lines hold its records, each with
    its machine's inst, and no machine.launched. The real gather and build run, and CloudTrail answers as the listener's role does (no grant)."""
    run_gate, blacksmith = GateJobFromRecords.run_gate, GateJobFromRecords.blacksmith

    def test_its_verdict_comes_from_the_listeners_own_lines_and_cloudtrail_is_never_asked(self):
        asked = []

        def aws(profile, *args):
            asked.append(args[:2])
            if args[0] == "cloudtrail":
                raise SystemExit("aws cloudtrail lookup-events: An error occurred (AccessDeniedException): not authorized to perform: cloudtrail:LookupEvents")
            return {}
        recs = [dict(record(f"g{i}", 1, 81, run=100 + i), inst="i-0abc") for i in range(5)]  # resumed: each record names its machine
        saved = (G.T.aws, G.T.insights, G.alarm_states)
        G.T.aws, G.T.insights, G.alarm_states = aws, (lambda *a, **k: []), (lambda *a, **k: {})
        try:
            code, out, _, _ = self.run_gate(recs, self.blacksmith(8), extra=("--canary",), timeline=True)
        finally:
            G.T.aws, G.T.insights, G.alarm_states = saved
        self.assertNotIn(("cloudtrail", "lookup-events"), asked)
        self.assertEqual(code, G.KEEP, out)
        self.assertRegex(out, r"canary verify-tools: KEEP")
        self.assertRegex(out, r"unexplained p50 \(timeline\)\s+\d")


def dispatched(e, identity="superci-id-4cpu-0001"):
    """A job.record of a job the identity plane ran: queue_time is when the identity's shim brought it, the runner is the identity."""
    return dict(e, dispatch=True, runner=identity)


def rest_of_dispatched(e, created_before, jid, attempt=1, identity="superci-id-4cpu-0001"):
    """The REST job a dispatched record is: created created_before seconds before the shim's arrival, completed a second after the record's finish."""
    j = gh_job(jid, e["run"], attempt, "success", T.ts(e["queue_time"]) - created_before, T.ts(e["start_time"]), T.ts(e["finish_time"]) + 1, name=e["name"])
    j.update(runner_name=identity)
    return j


class StubGitHub:
    """The jobs listing of canned runs, counting the runs it was asked about."""
    runs = {}
    asked = []

    def __init__(self, repo="", cache=None):
        self.calls = 0

    def run_jobs(self, run_id, attempts="latest", fresh=False):
        StubGitHub.asked.append((run_id, attempts))
        self.calls += 1
        return list(StubGitHub.runs[run_id])


class DispatchedWaitFromGitHub(unittest.TestCase):
    """A dispatched job waits for a free identity at GitHub, before its shim brings it to the dispatcher: its record's queue_time is the
    shim's arrival, so the wait is measured from GitHub's own created_at or a size short of identities reads as fast."""

    def setUp(self):
        StubGitHub.runs, StubGitHub.asked = {}, []

    def test_a_dispatched_jobs_wait_starts_at_githubs_created_at_not_the_shims_arrival(self):
        e = dispatched(record("g1", 1, 81, run=7))
        StubGitHub.runs[7] = [rest_of_dispatched(e, 300, 11)]
        jobs, n, unmatched = G.with_github_created(StubGitHub(), [e])
        o = G.is_obs(jobs[0], {"head_branch": "", "head_sha": ""})
        self.assertEqual((n, unmatched, o.queue, o.wall), (1, [], 301.0, 81.0), "queued 300 s at GitHub, 1 s from the shim's arrival to a machine")
        self.assertEqual(G.is_obs(G.synth_job(e), {"head_branch": "", "head_sha": ""}).queue, 1.0, "the record alone reads 1 s")

    def test_one_listing_serves_every_job_of_a_run_and_a_record_that_is_not_dispatched_asks_nothing(self):
        legs = [dispatched(record(f"g{i}", 1, 81, run=7, name=f"verify-tools ({i})")) for i in range(3)]
        plain = record("p", 1, 81, run=8)
        StubGitHub.runs[7] = [rest_of_dispatched(e, 40, 20 + i) for i, e in enumerate(legs)]
        jobs, n, unmatched = G.with_github_created(StubGitHub(), legs + [plain])
        self.assertEqual((n, unmatched, StubGitHub.asked), (3, [], [(7, "all")]), "one call for the run, every attempt, and none for run 8")
        self.assertEqual([G.is_obs(j, {"head_branch": "", "head_sha": ""}).queue for j in jobs], [41.0, 41.0, 41.0, 1.0])

    def test_a_rerun_is_told_from_its_first_attempt_and_has_no_queue_wait(self):
        first = dispatched(record("g1", 1, 81, run=7, queued_at=1_000_000.0))
        again = dispatched(record("g2", 1, 81, run=7, queued_at=1_000_600.0))
        StubGitHub.runs[7] = [rest_of_dispatched(first, 5, 11, 1), dict(rest_of_dispatched(again, 5, 12, 2), created_at=T.iso(1_000_000.0 - 5))]
        jobs, _, unmatched = G.with_github_created(StubGitHub(), [first, again])
        a, b = (G.is_obs(j, {"head_branch": "", "head_sha": ""}) for j in jobs)
        self.assertEqual((unmatched, a.queue, a.attempt, b.queue, b.attempt), ([], 6.0, 1, None, 2), "the attempt is the one that completed at the record's finish, and a rerun keeps its first attempt's created_at")

    def test_a_job_of_another_identity_or_name_is_not_the_record(self):
        e = dispatched(record("g1", 1, 81, run=7))
        StubGitHub.runs[7] = [rest_of_dispatched(e, 300, 11, identity="superci-id-4cpu-0002"), dict(rest_of_dispatched(e, 300, 12), name="other")]
        _, _, unmatched = G.with_github_created(StubGitHub(), [e])
        self.assertEqual(unmatched, [e])

    def test_a_dispatched_record_no_rest_job_fits_fails_a_row_and_keeps_the_arrival_as_its_lower_bound(self):
        e = dispatched(record("g1", 1, 81, run=7))
        StubGitHub.runs[7] = []
        jobs, n, unmatched = G.with_github_created(StubGitHub(), [e])
        self.assertEqual(G.is_obs(jobs[0], {"head_branch": "", "head_sha": ""}).queue, 1.0)
        row = G.dispatched_row(n, unmatched)[0]
        self.assertEqual((row.name, row.value, row.status), ("dispatched wait from GitHub", "0 of 1", G.FAIL))
        self.assertEqual(G.dispatched_row(0, []), [], "no dispatched job, no row")
        self.assertEqual(G.dispatched_row(2, [])[0].status, G.PASS)

    def test_the_timeline_of_a_dispatched_job_still_starts_where_the_dispatcher_saw_it(self):
        e = dispatched(record("g1", 1, 81, run=7))
        StubGitHub.runs[7] = [rest_of_dispatched(e, 300, 11)]
        j = G.with_github_created(StubGitHub(), [e])[0][0]
        self.assertEqual(G.timeline_job(j)["created_at"], e["queue_time"])
        self.assertEqual(G.timeline_job(G.synth_job(record("g2", 1, 81)))["created_at"], T.iso(1_000_000.0))


class GateJobDispatched(unittest.TestCase):
    """cmd_job over dispatched records: a size starved of identities fails the gate."""
    run_gate = GateJobFromRecords.run_gate
    blacksmith = GateJobFromRecords.blacksmith

    def dispatched_records(self, n, created_before):
        recs = [dispatched(record(f"g{i}", 1, 81, run=100 + i)) for i in range(n)]
        return recs, {100 + i: [rest_of_dispatched(e, created_before, 900 + i)] for i, e in enumerate(recs)}

    def test_jobs_that_waited_five_minutes_for_an_identity_fail_queue_wait_though_every_record_says_one_second(self):
        recs, github = self.dispatched_records(5, 300)
        code, out, calls, _ = self.run_gate(recs, self.blacksmith(8), github_runs=github)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+queue wait p50\s+301\.0 s")
        self.assertRegex(out, r"PASS\s+dispatched wait from GitHub\s+5 of 5")
        self.assertEqual(sorted(c for c in calls if c < 5000), [100 + i for i in range(5)], "one listing for each dispatched run")
        self.assertIn("GitHub read for the created_at of 5 dispatched jobs", out)

    def test_jobs_an_identity_took_at_once_pass_as_the_record_says(self):
        recs, github = self.dispatched_records(5, 1)
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8), github_runs=github)
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"PASS\s+queue wait p50\s+2\.0 s")

    def test_a_dispatched_record_with_no_job_at_github_fails_the_gate(self):
        recs, github = self.dispatched_records(5, 1)
        github[100] = []
        code, out, _, _ = self.run_gate(recs, self.blacksmith(8), github_runs=github)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL\s+dispatched wait from GitHub\s+4 of 5")


class GateScaleDispatched(unittest.TestCase):
    def collect(self, recs, github):
        lo = 1_000_000.0
        StubGitHub.runs, StubGitHub.asked = github, []
        saved = (G.T.GitHub, G.T.listener_events, G.T.insights, G.metric, G.claim_objects, G.alarm_states, G.runs_of)
        G.T.GitHub = StubGitHub
        G.runs_of = lambda *a, **k: self.fail("runs were listed")
        G.T.listener_events = lambda profile, lo_, hi_, where=None: recs if where else []
        G.T.insights = lambda *a, **k: []
        G.metric = lambda *a, **k: []
        G.claim_objects = lambda *a, **k: set()
        G.alarm_states = lambda *a, **k: {}
        try:
            with tempfile.TemporaryDirectory() as d:
                trace = os.path.join(d, "t.json")
                with open(trace, "w") as fh:
                    json.dump({"jobs": [{}] * len(recs)}, fh)
                a = G.build_parser().parse_args(["--cache", d, "scale", "--from", T.iso(lo), "--to", T.iso(lo + 60), "--trace", trace, "--superci-source", "events"])
                return G.collect_scale(a)[0]
        finally:
            G.T.GitHub, G.T.listener_events, G.T.insights, G.metric, G.claim_objects, G.alarm_states, G.runs_of = saved

    def test_a_replay_of_dispatched_jobs_reads_each_wait_from_github_and_fails_queue_wait_for_a_starved_size(self):
        recs = [dispatched(record(f"g{i}", 1, 30, run=i + 1, workflow="superci-load.yml", branch="ci/superci-load-pull-x", queued_at=1_000_005.0)) for i in range(10)]
        s = self.collect(recs, {i + 1: [rest_of_dispatched(e, 120, 50 + i)] for i, e in enumerate(recs)})
        self.assertEqual((s.dispatched, s.dispatched_unmatched, sorted(set(s.waits))), (10, [], [121.0]))
        rows = rows_by_name(G.evaluate_scale(s))
        self.assertEqual((rows["queue wait p50"].status, rows["queue wait p90"].status, rows["dispatched wait from GitHub"].status), (G.FAIL, G.FAIL, G.PASS))

    def test_scale_sets_records_still_ask_github_nothing(self):
        recs = [record(f"g{i}", 1, 30, run=i + 1, workflow="superci-load.yml", branch="ci/superci-load-pull-x", queued_at=1_000_005.0) for i in range(3)]
        s = self.collect(recs, {})
        self.assertEqual((s.dispatched, StubGitHub.asked, s.waits), (0, [], [1.0, 1.0, 1.0]))
        self.assertNotIn("dispatched wait from GitHub", rows_by_name(G.evaluate_scale(s)))


class FakeHTTP:
    """What `gh api` answers for a run's jobs listing, counting the calls: the only stub under the real Cache and GitHub."""

    def __init__(self):
        self.runs, self.calls = {}, []

    def __call__(self, argv, capture_output=True, text=True):
        run = int(__import__("re").search(r"runs/(\d+)/jobs", argv[2]).group(1))
        self.calls.append(run)
        jobs = self.runs[run]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"total_count": len(jobs), "jobs": jobs}), stderr="")


def in_progress(j):
    return dict(j, completed_at=None, conclusion=None, status="in_progress", runner_name=None)


class CachedRunListing(unittest.TestCase):
    """A listing read while its run was in flight, or before a rerun began, must not stay as it was: the check that follows reads it again."""

    def setUp(self):
        self.http, self.saved, self.personal = FakeHTTP(), subprocess.run, T.AUTH.personal
        T.AUTH.personal = True  # the stub stands for gh itself; the credential it is given is tested elsewhere
        subprocess.run = self.http
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = T.Cache(self.tmp.name)

    def tearDown(self):
        subprocess.run = self.saved
        T.AUTH.personal = self.personal
        self.tmp.cleanup()

    def check(self, recs):
        """One check of the gate: a new GitHub over the same cache directory, as a rerun of the command has."""
        before = len(self.http.calls)
        jobs, n, unmatched = G.with_github_created(T.GitHub("o/r", self.cache), recs)
        return jobs, unmatched, len(self.http.calls) - before

    def test_a_run_in_flight_at_the_first_check_is_matched_at_the_next_with_one_new_call(self):
        a, b = (dispatched(record(f"g{i}", 1, 81, run=7, name=f"verify-tools ({i})")) for i in (1, 2))
        done_a, done_b = rest_of_dispatched(a, 40, 11), rest_of_dispatched(b, 40, 12)
        self.http.runs[7] = [done_a, in_progress(done_b)]
        _, unmatched, calls = self.check([a])
        self.assertEqual((unmatched, calls), ([], 1))
        self.http.runs[7] = [done_a, done_b]
        jobs, unmatched, calls = self.check([a, b])
        self.assertEqual((unmatched, calls), ([], 1), "the in-flight listing was not kept, so b is read from GitHub once")
        self.assertEqual(G.is_obs(jobs[1], {"head_branch": "", "head_sha": ""}).queue, 41.0)
        self.assertEqual(self.check([a, b])[1:], ([], 0), "now every job has completed, and the listing is kept")

    def test_a_listing_kept_complete_is_read_again_once_for_a_rerun_attempt_it_lacks(self):
        first = dispatched(record("g1", 1, 81, run=7, queued_at=1_000_000.0))
        again = dispatched(record("g2", 1, 81, run=7, queued_at=1_000_600.0))
        j1 = rest_of_dispatched(first, 5, 11, 1)
        self.http.runs[7] = [j1]
        self.assertEqual(self.check([first])[1:], ([], 1))
        self.assertEqual(self.check([first])[1:], ([], 0), "the complete listing is kept")
        self.http.runs[7] = [j1, dict(rest_of_dispatched(again, 5, 12, 2), created_at=T.iso(1_000_000.0 - 5))]
        jobs, unmatched, calls = self.check([first, again])
        self.assertEqual((unmatched, calls), ([], 1), "attempt 2 is not in the kept listing: one uncached read")
        self.assertEqual([G.is_obs(j, {"head_branch": "", "head_sha": ""}).attempt for j in jobs], [1, 2])
        self.assertEqual(self.check([first, again])[1:], ([], 0), "the read replaced the kept listing")

    def test_a_run_whose_jobs_all_match_makes_no_new_call(self):
        recs = [dispatched(record(f"g{i}", 1, 81, run=7, name=f"verify-tools ({i})")) for i in (1, 2, 3)]
        self.http.runs[7] = [rest_of_dispatched(e, 30, 20 + i) for i, e in enumerate(recs)]
        self.assertEqual(self.check(recs)[1:], ([], 1))
        self.assertEqual(self.check(recs)[1:], ([], 0))

    def test_records_no_listing_matches_cost_one_extra_read_a_run_not_one_a_record(self):
        recs = [dispatched(record(f"g{i}", 1, 81, run=7, name=f"verify-tools ({i})")) for i in (1, 2)]
        self.http.runs[7] = []
        _, unmatched, calls = self.check(recs)
        self.assertEqual((len(unmatched), calls), (2, 2), "the listing, and its one second read")


# ---------------------------------------------------------------------------------------------------------------------
# GitHub is read on the App's budget, never on the shared personal token unless the operator says so.
# ---------------------------------------------------------------------------------------------------------------------

PULL = os.path.normpath(os.path.join(HERE, "..", ".."))
GH_STUB = """printf '%s\\t%s\\n' "${GH_TOKEN-UNSET}" "$*" >> "$GHLOG"
printf '%s\\t%s\\t%s\\n' "${GH_TOKEN-UNSET}" "${GH_SHIM_KEEP_TOKEN-UNSET}" "$*" >> "$GHLOG.env"
case "$*" in
  *rate_limit*) if [ "${GH_TOKEN-}" = "@TOKEN@" ]; then echo ${APP_REMAINING:-4000}; else echo ${PERSONAL_REMAINING:-0}; fi ;;
  *actions/variables/SUPERCI_JOBS*) echo '["verify-tools"]' ;;
  *actions/workflows/*) if [ -n "${RUN_CREATED-}" ]; then echo '{"total_count":1,"workflow_runs":[{"id":7,"created_at":"'$RUN_CREATED'","head_branch":"main"}]}'; else echo '{"total_count":0,"workflow_runs":[],"jobs":[]}'; fi ;;
  *) echo '{"total_count":0,"workflow_runs":[],"jobs":[]}' ;;
esac
""".replace("@TOKEN@", APP_TOKEN)


class Sandbox(unittest.TestCase):
    """A PATH of stub aws, gh and sleep, and a log of every gh call with the GH_TOKEN it ran with."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp, "gh.log")
        open(self.log, "w").close()
        for name, body in {
            "gh": GH_STUB,
            "aws": 'case "$*" in *get-caller-identity*) echo 243891825325 ;; *) echo "stub aws: no network in tests" >&2; exit 1 ;; esac\n',
            "sleep": "exec /bin/sleep 1\n",
        }.items():
            path = os.path.join(self.bin, name)
            with open(path, "w") as fh:
                fh.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        self.env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "SUPERCI_PERSONAL_TOKEN")}
        self.env.update(PATH=self.bin + os.pathsep + os.environ["PATH"], GHLOG=self.log, SUPERCI_APP_TOKEN_CMD=TOKEN_OK, SUPERCI_TEST="1")

    def gh_calls(self):
        with open(self.log) as fh:
            return [tuple(line.rstrip("\n").split("\t", 1)) for line in fh if line.strip()]

    def gh_envs(self):
        """(GH_TOKEN, GH_SHIM_KEEP_TOKEN, args) of every gh call: what the stub saw in its environment."""
        path = self.log + ".env"
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return [tuple(line.rstrip("\n").split("\t", 2)) for line in fh if line.strip()]

    def assert_app_calls_keep_the_token(self, token, only=None):
        calls = [c for c in self.gh_envs() if c[0] == token and (only is None or only in c[2])]
        self.assertTrue(calls, (token, only, self.gh_envs()))
        for tok, keep, args in calls:
            self.assertEqual(keep, "1", f"GH_SHIM_KEEP_TOKEN=1 on the App-token call `gh {args}`")


class GateReadsOnTheAppBudget(Sandbox):
    def run_gate(self, *argv, token_cmd=None, env=None):
        """gate.main in this process with the sandbox's PATH, returning (SystemExit code or None, stdout, stderr)."""
        env = dict(self.env, **({"SUPERCI_APP_TOKEN_CMD": token_cmd} if token_cmd else {}), **(env or {}))
        saved_env, saved_auth = dict(os.environ), getattr(T, "AUTH", None)
        os.environ.clear()
        os.environ.update(env)
        if saved_auth is not None:
            T.AUTH = T.apptoken.Auth()
        out, err, code = io.StringIO(), io.StringIO(), None
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                G.main(["--cache", os.path.join(self.tmp, "cache"), *argv])
        except SystemExit as e:
            code = e.code
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
            if saved_auth is not None:
                T.AUTH = saved_auth
        return code, out.getvalue(), err.getvalue()

    def job_args(self, *more):
        limits = os.path.join(self.tmp, "limits.tsv")
        with open(limits, "w") as fh:
            fh.write("lint-test-backend.yml\tverify-tools\t200\tx\n")
        return [*more, "job", "verify-tools", "--branch-glob", "main", "--limits", limits, "--superci-source", "github"]

    def test_the_gate_refuses_without_an_app_token_and_makes_no_gh_call(self):
        code, out, err = self.run_gate(*self.job_args(), token_cmd=TOKEN_DOWN)
        self.assertEqual(code, 2, (out, err))
        self.assertIn("refusing: no GitHub App token", err)
        self.assertIn("--personal-token", err, "the refusal says how to spend the personal budget on purpose")
        self.assertNotIn("Connection timed out", out)
        self.assertEqual(self.gh_calls(), [], "a refused gate reads nothing from GitHub")

    def test_the_override_is_announced_and_reads_on_the_callers_own_credential(self):
        code, out, err = self.run_gate(*self.job_args("--personal-token"), token_cmd=TOKEN_DOWN)
        self.assertIn("spending the shared personal", err)
        self.assertNotIn("refusing", err)
        calls = self.gh_calls()
        self.assertTrue(calls, "the gate read GitHub once it was allowed to")
        self.assertEqual({tok for tok, _ in calls}, {"UNSET"}, "no App token was made, so no call carries one")

    def test_with_an_app_token_every_gh_call_carries_it(self):
        code, out, err = self.run_gate(*self.job_args())
        calls = self.gh_calls()
        self.assertTrue(calls, (code, out, err))
        self.assertEqual({tok for tok, _ in calls}, {APP_TOKEN}, calls)
        self.assertNotIn(APP_TOKEN, out + err, "the token is never printed")

    def test_with_an_app_token_every_gh_call_keeps_it_past_a_host_wrapper(self):
        code, out, err = self.run_gate(*self.job_args())
        self.assert_app_calls_keep_the_token(APP_TOKEN)
        self.assertEqual({tok for tok, _, _ in self.gh_envs()}, {APP_TOKEN})

    def test_a_personal_token_call_does_not_ask_the_wrapper_to_keep_anything(self):
        self.run_gate(*self.job_args("--personal-token"), token_cmd=TOKEN_DOWN)
        envs = self.gh_envs()
        self.assertTrue(envs)
        self.assertEqual({keep for _, keep, _ in envs}, {"UNSET"}, envs)

    def test_a_scale_window_the_records_cover_needs_no_token_to_start(self):
        code, out, err = self.run_gate("scale", "--from", "2026-11-25T14:00:00Z", "--to", "2026-11-25T14:01:00Z", "--trace", os.path.join(self.tmp, "none.json"),
                                       "--superci-source", "events", token_cmd=TOKEN_DOWN)
        self.assertNotIn("refusing: no GitHub App token", err)
        self.assertEqual(self.gh_calls(), [])

    def read_limits(self, token_cmd, **env):
        """gate.gh_raw for ci-limits.tsv in this process with the sandbox's PATH: (what it returned or the refusal raised, stderr)."""
        saved_env, saved_auth = dict(os.environ), T.AUTH
        os.environ.clear()
        os.environ.update(self.env, SUPERCI_APP_TOKEN_CMD=token_cmd, **env)
        T.AUTH = T.apptoken.Auth()
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                try:
                    return G.gh_raw("scripts/verify/ci-limits.tsv"), err.getvalue()
                except T.apptoken.AppTokenRefused as e:
                    return e, err.getvalue()
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
            T.AUTH = saved_auth

    def test_the_limits_file_is_read_on_the_contents_token(self):
        got, err = self.read_limits(TOKEN_SCOPED)
        self.assertNotIsInstance(got, Exception, got)
        self.assertEqual({tok for tok, _ in self.gh_calls()}, {LIMITS_TOKEN}, "ci-limits.tsv is read with the contents token, not the actions token and not the personal one")
        self.assertNotIn("personal-token exception", err)
        self.assertNotIn(LIMITS_TOKEN, err)

    def test_a_refused_contents_token_stops_the_gate_with_the_reason_and_the_limits_hint(self):
        code, out, err = self.run_gate("job", "verify-tools", "--branch-glob", "main", "--superci-source", "github", token_cmd=TOKEN_SCOPED, env={"REFUSE_SCOPES": "contents"})
        self.assertEqual(code, 2, (out, err))
        self.assertIn("refusing: no GitHub App token for contents", err)
        self.assertIn("the repository permission", err, "the listener's reason is shown")
        self.assertIn("--limits FILE", err, "and how to go on without the call")
        self.assertNotIn("ghs_", out + err)
        self.assertNotIn("UNSET", {tok for tok, _ in self.gh_calls()}, "a refused contents token falls back to nothing")
        self.assertFalse([a for _, a in self.gh_calls() if "contents/" in a], "no limits read was made")

    def test_with_limits_file_no_contents_token_is_asked_for(self):
        asks = os.path.join(self.tmp, "asks")
        self.run_gate(*self.job_args(), token_cmd=TOKEN_SCOPED, env={"SCOPE_ASKS": asks})
        with open(asks) as fh:
            self.assertEqual(set(fh.read().split()), {"actions"})


class CanaryReadsOnTheAppBudget(Sandbox):
    def canary(self, token_cmd=None, **extra):
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2))
        env = dict(self.env, EVERY="600", LOG=self.tmp, **extra)
        if token_cmd:
            env["SUPERCI_APP_TOKEN_CMD"] = token_cmd
        p = subprocess.run(["bash", os.path.join(HERE, "canary.sh"), "2026-11-27T00:00:00Z", until, "verify-tools"], env=env, capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout, p.stderr

    def test_the_floor_check_reads_with_the_token_the_checks_use(self):
        code, out, err = self.canary(APP_REMAINING="100")
        rate = [tok for tok, args in self.gh_calls() if "rate_limit" in args]
        self.assertTrue(rate, (code, out, err))
        self.assertEqual(set(rate), {APP_TOKEN}, "the floor read another token's budget than the checks spend")
        self.assertIn("skipped, 100 GitHub reads left", out, "and it is the App's budget the floor compares with 1,500")
        self.assertNotIn(APP_TOKEN, out + err)

    def test_the_floor_read_and_the_variable_read_keep_their_tokens_past_a_host_wrapper(self):
        self.canary(TOKEN_SCOPED, APP_REMAINING="100")
        self.assert_app_calls_keep_the_token(APP_TOKEN, "rate_limit")
        self.assert_app_calls_keep_the_token(VARS_TOKEN, "actions/variables/SUPERCI_JOBS")

    def test_the_personal_canary_reads_do_not_ask_the_wrapper_to_keep_anything(self):
        self.canary(TOKEN_DOWN, SUPERCI_PERSONAL_TOKEN="1", PERSONAL_REMAINING="100")
        envs = self.gh_envs()
        self.assertTrue(envs)
        self.assertEqual({keep for _, keep, _ in envs}, {"UNSET"}, envs)

    def test_a_canary_without_an_app_token_refuses_and_reads_nothing(self):
        code, out, err = self.canary(TOKEN_DOWN)
        self.assertEqual(code, 2, (out, err))
        self.assertIn("refusing: no GitHub App token", err)
        self.assertEqual(self.gh_calls(), [])

    def test_the_override_is_announced_and_leaves_the_calls_on_the_personal_credential(self):
        code, out, err = self.canary(TOKEN_DOWN, SUPERCI_PERSONAL_TOKEN="1", PERSONAL_REMAINING="100")
        self.assertIn("spending the shared personal", err)
        self.assertNotIn("refusing", err)
        rate = [tok for tok, args in self.gh_calls() if "rate_limit" in args]
        self.assertTrue(rate and set(rate) == {"UNSET"}, (code, out, err))
        self.assertIn("skipped, 100 GitHub reads left", out)

    def test_the_variable_is_read_on_the_variables_token(self):
        code, out, err = self.canary(TOKEN_SCOPED, APP_REMAINING="100")
        var = [tok for tok, args in self.gh_calls() if "actions/variables/SUPERCI_JOBS" in args]
        self.assertTrue(var, (code, out, err))
        self.assertEqual(set(var), {VARS_TOKEN}, "SUPERCI_JOBS is read with the variables token, neither the actions token nor the personal one")
        self.assertNotIn("personal-token exception", err)
        self.assertNotIn(VARS_TOKEN, out + err)

    def test_a_refused_variables_token_skips_the_check_aloud_and_reads_nothing_on_the_personal_token(self):
        code, out, err = self.canary(TOKEN_SCOPED, REFUSE_SCOPES="variables")
        self.assertIn("no GitHub App token, no check (SUPERCI_JOBS, variables:", out, (out, err))
        self.assertEqual([a for _, a in self.gh_calls() if "actions/variables" in a], [])


class CanaryTree(Sandbox):
    """canary.sh beside a gate.py that is a stub (by default one answering ROLL BACK, exit 3), over a gh stub that records every call and its GH_TOKEN."""

    def setUp(self):
        super().setUp()
        # Writes of the variable are logged by the gh stub like every call; a write with a token in FAIL_WRITE_FOR fails like GitHub's 403.
        self.env.update(SUPERCI_APP_TOKEN_CMD=TOKEN_SCOPED, SCOPE_ASKS=os.path.join(self.tmp, "asks"))
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        body = body.replace('case "$*" in\n', 'case "$*" in\n  *"variable set"*|*"variable delete"*) [ "${GH_TOKEN-UNSET}" = "${FAIL_WRITE_FOR-}" ] && { echo "HTTP 403: Resource not accessible by integration" >&2; exit 1; }; touch "$GHLOG.written"; echo ok ;;\n', 1)
        # After a write of the variable GitHub no longer finds it (the stub's deleted it), so a later tick has nothing to check.
        body = body.replace('case "$*" in\n', 'if [ -e "$GHLOG.written" ]; then case "$*" in *actions/variables/SUPERCI_JOBS*) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;; esac; fi\ncase "$*" in\n', 1)
        with open(gh, "w") as fh:
            fh.write(body)

    def tree(self, gate="print('canary FAIL: stub')\nraise SystemExit(3)\n"):
        root = os.path.join(self.tmp, "tree")
        os.makedirs(os.path.join(root, "gate"), exist_ok=True)
        os.makedirs(os.path.join(root, "timeline"), exist_ok=True)
        shutil.copy(os.path.join(HERE, "canary.sh"), os.path.join(root, "gate", "canary.sh"))
        shutil.copy(os.path.join(HERE, "..", "timeline", "apptoken.py"), os.path.join(root, "timeline", "apptoken.py"))
        shutil.copy(os.path.join(HERE, "..", "timeline", "timeline.py"), os.path.join(root, "timeline", "timeline.py"))
        with open(os.path.join(root, "gate", "gate.py"), "w") as fh:
            fh.write(gate)
        return os.path.join(root, "gate", "canary.sh")

    def rollback(self, gate="print('canary FAIL: stub')\nraise SystemExit(3)\n", lasts=2, jobs=("verify-tools",), **extra):
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + lasts))
        env = dict(self.env, EVERY="600", LOG=self.tmp, APP_REMAINING="4000", **extra)
        return subprocess.run(["bash", self.tree(gate), "2026-11-27T00:00:00Z", until, *jobs], env=env, capture_output=True, text=True, timeout=300)

    def gh_prefix(self, text):
        """Put shell text in the gh stub ahead of its main case (after the stub's own handling of a variable written)."""
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        assert body.count('case "$*" in\n') >= 1
        with open(gh, "w") as fh:
            fh.write(body.replace('case "$*" in\n', text + '\ncase "$*" in\n', 1))

    def other_on_reads(self):
        """Reads of SUPERCI_JOBS number from 1 (the start's probe, then each tick's read, then a rollback's): those from OTHER_FROM to OTHER_TO list another job only, and from FAIL_FROM on answer 502."""
        self.gh_prefix('''case "$*" in *actions/variables/SUPERCI_JOBS*) n=$(($(cat "$GHLOG.nreads" 2>/dev/null || echo 0)+1)); echo $n > "$GHLOG.nreads"
  if [ $n -ge ${OTHER_FROM:-99999} ] && [ $n -le ${OTHER_TO:-99999} ]; then echo '["other"]'; exit 0; fi
  if [ $n -ge ${FAIL_FROM:-99999} ]; then echo "gh: HTTP 502: Bad Gateway" >&2; exit 1; fi ;; esac''')

    def stateful_jobs(self):
        """SUPERCI_JOBS as a file ($JOBS_FILE; absent = unset): the gh stub reads it, `variable set` writes it and `variable delete` removes it."""
        self.gh_prefix('''case "$*" in
  *actions/variables/SUPERCI_JOBS*) if [ -e "$JOBS_FILE" ]; then cat "$JOBS_FILE"; exit 0; else echo "gh: Not Found (HTTP 404)" >&2; exit 1; fi ;;
  "variable set"*) for a; do last=$a; done; printf %s "$last" > "$JOBS_FILE"; echo ok; exit 0 ;;
  "variable delete"*) rm -f "$JOBS_FILE"; echo ok; exit 0 ;;
esac''')
        self.env["JOBS_FILE"] = os.path.join(self.tmp, "jobs.json")

    def rollback_measured(self, **extra):
        """rollback() under the largest memory the watch's descendants may take (1 GiB of address space), returning its (returncode, stdout, stderr) with .maxrss in KiB and .t_end."""
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        env = dict(self.env, EVERY="600", LOG=self.tmp, APP_REMAINING="4000", **extra)
        wrap = ("import json, resource, subprocess, sys, time\nresource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))\n"
                "p = subprocess.run(sys.argv[1:], capture_output=True, text=True)\n"
                "print(json.dumps([p.returncode, p.stdout, p.stderr, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, time.time()]))\n")
        q = subprocess.run([sys.executable, "-I", "-c", wrap, "bash", self.tree(), "2026-11-27T00:00:00Z", until, "verify-tools"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(q.returncode, 0, q.stderr)
        code, out, err, rss, t_end = json.loads(q.stdout)
        return collections.namedtuple("Run", "returncode stdout stderr maxrss t_end")(code, out, err, rss, t_end)

    def writes(self):
        return [(tok, args) for tok, args in self.gh_calls() if args.startswith("variable ")]

    def refuse_after(self, n):
        """A token command that answers the first n asks for the variables scope and refuses the rest."""
        counter = os.path.join(self.tmp, "vasks")
        cmd = stub("after", f"""if [ "${{SUPERCI_TOKEN_SCOPE:-actions}}" = variables ]; then
  k=$(($(cat {counter} 2>/dev/null || echo 0)+1)); echo $k > {counter}
  [ $k -gt {n} ] && {{ printf 'the superci App installation lacks the repository permission "actions_variables: write"\\n422\\n'; exit 0; }}
fi
exec {TOKEN_SCOPED}
""")
        return {"SUPERCI_APP_TOKEN_CMD": cmd}



class CanaryChecksAtOnce(CanaryTree):
    """The first check comes right after the start probe, not after a first EVERY sleep (Nov 28: the unit-tests canary started 03:08:42Z, a shard failed
    03:13:37Z, and the first check was due 03:18:53Z). A trace file gets a line for each gate call and each sleep, in order."""

    def setUp(self):
        super().setUp()
        self.trace = os.path.join(self.tmp, "trace")
        self.clock = os.path.join(self.tmp, "clock")
        for name, body in {
            "sleep": 'echo "sleep $1" >> "$TRACE"\necho $(( $(cat "$VCLOCK" 2>/dev/null || echo 0) + ${1%%[!0-9]*} )) > "$VCLOCK"\n',
            "date": 'off=$(cat "$VCLOCK" 2>/dev/null || echo 0)\n[ "$1 $2" = "-u +%s" ] && { echo $(( $(/bin/date +%s) + off )); exit 0; }\nexec /bin/date "$@"\n',
        }.items():
            path = os.path.join(self.bin, name)
            with open(path, "w") as fh:
                fh.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        self.env.update(TRACE=self.trace, VCLOCK=self.clock)

    GATE = "import os\nopen(os.environ['TRACE'], 'a').write('gate\\n')\nprint('canary keep')\nraise SystemExit(0)\n"

    def seen(self):
        with open(self.trace) as fh:
            return fh.read().split("\n")[:-1]

    def test_the_gate_is_called_once_before_any_sleep_and_the_watch_ends(self):
        p = self.rollback(gate=self.GATE, lasts=5)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual(self.seen(), ["gate"], "one check at the start, and no sleep: the next tick (EVERY 600 s) would start past UNTIL")
        self.assertEqual(p.stdout.count("canary keep"), 1, p.stdout)

    def test_each_tick_checks_and_then_sleeps_and_no_sleep_goes_past_until(self):
        p = self.rollback(gate=self.GATE, lasts=1000)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual(self.seen(), ["gate", "sleep 600", "gate"], "ticks at 0 and 600 s; the one at 1200 s is past UNTIL (1000 s), so the watch ends without sleeping to it")

    def test_a_rollback_in_the_first_check_exits_3_with_no_sleep(self):
        p = self.rollback(gate="import os\nopen(os.environ['TRACE'], 'a').write('gate\\n')\nprint('canary FAIL: stub')\nraise SystemExit(3)\n", lasts=1000, STOP_ON_ROLLBACK="1")
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        self.assertEqual(self.seen(), ["gate"])

    def test_once_is_one_tick_however_far_until_is(self):
        p = self.rollback(gate=self.GATE, lasts=86400, ONCE="1")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual(self.seen(), ["gate"], "ONCE=1: the tick checks and the watch ends, with no sleep (canaryd.py keeps the schedule)")

    def test_every_keeps_its_floor_of_600(self):
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        p = subprocess.run(["bash", self.tree(self.GATE), "2026-11-27T00:00:00Z", until, "verify-tools"], env=dict(self.env, EVERY="599", LOG=self.tmp), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2, (p.stdout, p.stderr))
        self.assertFalse(os.path.exists(self.trace), "the gate was not called")


class RollbackWritesOnTheVariablesToken(CanaryTree):
    """canary.sh beside a gate.py that is a stub answering ROLL BACK (exit 3), so only the rollback's own writes are run."""

    def test_the_rollback_writes_with_the_variables_token(self):
        p = self.rollback()
        self.assertIn("SUPERCI_JOBS was", p.stdout, (p.stdout, p.stderr))
        writes = self.writes()
        self.assertEqual([args for _, args in writes], ["variable delete SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono"], "verify-tools was the only job listed, so the variable is deleted")
        self.assertEqual({tok for tok, _ in writes}, {VARS_TOKEN}, "the rollback's write carries the variables token")
        self.assertNotIn("UNSET", {tok for tok, _ in self.gh_calls() if "actions/variables" in tok or "variable" in _})
        self.assertNotIn("personal-token exception", p.stderr)
        self.assertNotIn("ROLLBACK FAILED", p.stdout)
        self.assertNotIn(VARS_TOKEN, p.stdout + p.stderr)

    def test_a_refused_variables_token_fails_the_rollback_loudly_and_writes_nothing(self):
        # The token is asked for by the start's probe and the tick's read, and again (VT_TTL=0) for the rollback, which the listener now refuses.
        p = self.rollback(VT_TTL="0", TOKEN_TIMEOUT="5", **self.refuse_after(2))
        self.assertIn("ROLLBACK FAILED", p.stdout, (p.stdout, p.stderr))
        self.assertIn("ROLLBACK FAILED", p.stderr, "and on stderr too")
        self.assertIn("SUPERCI_PERSONAL_TOKEN=1", p.stdout, "it says how to roll back on the personal token")
        self.assertEqual(self.writes(), [], "nothing was written, with any token")
        self.assertNotIn("ghs_", p.stdout + p.stderr)

    def test_the_rollbacks_read_and_delete_keep_the_variables_token_past_a_host_wrapper(self):
        p = self.rollback()
        self.assertIn("SUPERCI_JOBS was", p.stdout, (p.stdout, p.stderr))
        self.assert_app_calls_keep_the_token(VARS_TOKEN, "actions/variables/SUPERCI_JOBS")
        self.assert_app_calls_keep_the_token(VARS_TOKEN, "variable delete")
        self.assert_app_calls_keep_the_token(APP_TOKEN, "rate_limit")

    def test_the_personal_rollback_write_does_not_ask_the_wrapper_to_keep_anything(self):
        self.rollback(SUPERCI_PERSONAL_TOKEN="1", PERSONAL_REMAINING="4000", VT_TTL="0", TOKEN_TIMEOUT="5", **self.refuse_after(0))
        writes = [c for c in self.gh_envs() if c[2].startswith("variable ")]
        self.assertTrue(writes)
        self.assertEqual({(tok, keep) for tok, keep, _ in writes}, {("UNSET", "UNSET")}, writes)

    def test_the_personal_token_is_used_for_the_rollback_only_when_the_operator_set_it(self):
        p = self.rollback(SUPERCI_PERSONAL_TOKEN="1", PERSONAL_REMAINING="4000", VT_TTL="0", TOKEN_TIMEOUT="5", **self.refuse_after(0))
        writes = self.writes()
        self.assertEqual([tok for tok, _ in writes], ["UNSET"], (p.stdout, p.stderr, self.gh_calls()))
        self.assertIn("personal-token exception SUPERCI_JOBS write", p.stderr, "the fallback says it is the personal budget")
        self.assertNotIn("ROLLBACK FAILED", p.stdout)
        self.assertIn("SUPERCI_JOBS was", p.stdout)

    def test_a_write_the_variables_token_is_refused_by_github_falls_back_only_when_asked(self):
        p = self.rollback(FAIL_WRITE_FOR=VARS_TOKEN)
        self.assertIn("ROLLBACK FAILED", p.stdout, (p.stdout, p.stderr))
        self.assertEqual({tok for tok, _ in self.writes()}, {VARS_TOKEN}, "one attempt on the App's token, none on the personal one")
        open(self.log, "w").close()
        p = self.rollback(FAIL_WRITE_FOR=VARS_TOKEN, SUPERCI_PERSONAL_TOKEN="1", PERSONAL_REMAINING="4000")
        self.assertEqual([tok for tok, _ in self.writes()][-1], "UNSET", (p.stdout, p.stderr))
        self.assertIn("personal-token exception SUPERCI_JOBS write", p.stderr)

    def test_an_endpoint_that_hangs_does_not_hang_the_rollback(self):
        hang = stub("hang", """if [ "${SUPERCI_TOKEN_SCOPE:-actions}" = variables ]; then exec /bin/sleep 60; fi
exec @OK@
""".replace("@OK@", TOKEN_SCOPED))
        start = time.time()
        p = subprocess.run(["bash", os.path.join(HERE, "canary.sh"), "unset"], env=dict(self.env, SUPERCI_APP_TOKEN_CMD=hang, TOKEN_TIMEOUT="1"),
                           capture_output=True, text=True, timeout=60)
        self.assertLess(time.time() - start, 30, "three asks of a second each, with the stubbed sleeps between")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("ROLLBACK FAILED", p.stdout)
        self.assertEqual(self.writes(), [])


class RollbackWhenNoReadAnswers(CanaryTree):
    """The rollback when GitHub answers none of its reads of SUPERCI_JOBS, and a gate that dies without a verdict."""

    def test_a_rollback_whose_five_reads_all_fail_deletes_the_variable_and_the_watch_goes_on(self):
        # The probe's read and the tick's read answer; every read after them (the rollback's five) gets a 502.
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        body = body.replace('case "$*" in\n', 'case "$*" in *actions/variables/SUPERCI_JOBS*) n=$(($(cat "$GHLOG.reads" 2>/dev/null || echo 0)+1)); echo $n > "$GHLOG.reads"; [ $n -gt 2 ] && [ ! -e "$GHLOG.written" ] && { echo "gh: HTTP 502: Bad Gateway" >&2; exit 1; } ;; esac\ncase "$*" in\n', 1)
        with open(gh, "w") as fh:
            fh.write(body)
        p = self.rollback()
        self.assertNotIn("unbound variable", p.stderr, (p.stdout, p.stderr))
        self.assertIn("GitHub did not answer reading SUPERCI_JOBS (try 5)", p.stdout, (p.stdout, p.stderr))
        self.assertIn("SUPERCI_JOBS unread after 5 tries: deleting it", p.stdout, (p.stdout, p.stderr))
        self.assertEqual([args for _, args in self.writes()], ["variable delete SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono"], "every job goes back to Blacksmith")
        self.assertEqual({tok for tok, _ in self.writes()}, {VARS_TOKEN}, "on the variables token")
        self.assertNotIn("ROLLBACK FAILED", p.stdout)

    def test_a_gate_that_dies_without_a_verdict_is_no_check(self):
        for code in (1, 137):
            p = self.rollback(gate=f"import sys\nprint('Traceback: boom ghs_leak_in_text')\nsys.exit({code})\n")
            self.assertIn("NO CHECK (the gate failed: Traceback: boom", p.stdout, (code, p.stdout, p.stderr))
            self.assertIn(f"(exit {code},", p.stdout)
            self.assertNotIn("ghs_leak_in_text", p.stdout, "a token-shaped word is scrubbed")
            self.assertEqual(self.writes(), [], "no verdict rolls nothing back")


class OperatorHearsOfARollback(CanaryTree):
    """ON_ROLLBACK and STOP_ON_ROLLBACK: a rollback (Nov 28 00:57:56Z, test-go) reaches the operator in minutes, not after 59 of reading a log."""

    def setUp(self):
        super().setUp()
        self.notes = os.path.join(self.tmp, "notes")
        # One line per call: the number of arguments, then the summary (the first of them).
        self.notifier = stub("notifier", '''printf '%s\\t%s\\n' "$#" "$1" >> "$NOTIFY_NOTES"\n[ -n "${NOTIFY_SAYS-}" ] && echo "$NOTIFY_SAYS"\nexit ${NOTIFY_EXIT:-0}\n''')
        self.env.update(NOTIFY_NOTES=self.notes, ON_ROLLBACK=self.notifier)

    def calls(self):
        if not os.path.exists(self.notes):
            return []
        with open(self.notes) as fh:
            return [tuple(line.rstrip("\n").split("\t", 1)) for line in fh if line.strip()]

    def test_a_rollback_calls_on_rollback_once_with_the_job_the_reason_and_the_variable_before_and_after(self):
        p = self.rollback()
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        calls = self.calls()
        self.assertEqual(len(calls), 1, (calls, p.stdout, p.stderr))
        argc, line = calls[0]
        self.assertEqual(argc, "1", "one argument: the summary")
        self.assertRegex(line, r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ ", "the UTC time leads")
        self.assertIn("verify-tools", line)
        self.assertIn("canary FAIL: stub", line, "the reason line the gate printed")
        self.assertIn('SUPERCI_JOBS was ["verify-tools"], now unset', line)
        self.assertEqual([args for _, args in self.writes()], ["variable delete SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono"])
        self.assertNotIn(VARS_TOKEN, line)

    def test_stop_on_rollback_exits_3_after_the_notice(self):
        p = self.rollback(lasts=60, STOP_ON_ROLLBACK="1")
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        self.assertEqual(len(self.calls()), 1, "the notice was made before the exit")
        self.assertIn("SUPERCI_JOBS was", p.stdout, "and so was the rollback")
        self.assertEqual(len(self.writes()), 1)

    def test_without_stop_on_rollback_the_watch_goes_on_to_its_end(self):
        p = self.rollback(lasts=3)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual(len(self.calls()), 1)

    def test_a_failing_on_rollback_neither_stops_the_watch_nor_undoes_the_rollback(self):
        # The first tick rolls back at once, so a later tick needs a next tick that starts before UNTIL: a virtual clock (date and sleep stubs) moves it 600 s.
        for name, body in {
            "date": 'off=$(cat "$VCLOCK" 2>/dev/null || echo 0)\n[ "$1 $2" = "-u +%s" ] && { echo $(( $(/bin/date +%s) + off )); exit 0; }\nexec /bin/date "$@"\n',
            "sleep": 'echo $(( $(cat "$VCLOCK" 2>/dev/null || echo 0) + ${1%%[!0-9]*} )) > "$VCLOCK"\n',
        }.items():
            path = os.path.join(self.bin, name)
            with open(path, "w") as fh:
                fh.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        p = self.rollback(lasts=1000, VCLOCK=os.path.join(self.tmp, "clock"), NOTIFY_EXIT="7", NOTIFY_SAYS="boom ghs_leak_in_text")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual(len(self.calls()), 1, "the rollback's notice, and no streak notice after it: the later ticks find SUPERCI_JOBS unset, which is no failure to check")
        self.assertIn("ON_ROLLBACK failed (exit 7): boom", p.stdout, "the failure is logged")
        self.assertNotIn("ghs_leak_in_text", p.stdout + p.stderr)
        self.assertEqual([args for _, args in self.writes()], ["variable delete SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono"], "the rollback stands")
        self.assertNotIn("ROLLBACK FAILED", p.stdout)
        after = p.stdout.split("ON_ROLLBACK failed", 1)[1]
        self.assertIn("SUPERCI_JOBS unset, nothing to check", after, "a later tick still ran")

    def test_a_failing_on_rollback_still_lets_stop_on_rollback_exit_3(self):
        p = self.rollback(lasts=60, STOP_ON_ROLLBACK="1", NOTIFY_EXIT="7")
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        self.assertIn("ON_ROLLBACK failed (exit 7)", p.stdout)

    def test_a_rollback_whose_write_fails_still_notifies_and_says_the_job_is_still_on_superci(self):
        p = self.rollback(lasts=3, FAIL_WRITE_FOR=VARS_TOKEN, STOP_ON_ROLLBACK="1")
        self.assertIn("ROLLBACK FAILED", p.stdout, (p.stdout, p.stderr))
        calls = self.calls()
        self.assertTrue(calls, (p.stdout, p.stderr))
        for argc, line in calls:
            self.assertEqual(argc, "1")
            self.assertIn("could NOT roll verify-tools back", line)
            self.assertIn("still on superci", line)
            self.assertIn("canary FAIL: stub", line)
            self.assertIn("ROLLBACK FAILED", line, "the cause the operator reads in the log")
        self.assertEqual(p.returncode, 0, "nothing was rolled back, so STOP_ON_ROLLBACK does not end the watch: the next tick tries again")
        self.assertNotIn(VARS_TOKEN, "".join(line for _, line in calls))

    def test_the_notifier_gets_path_home_lang_and_notify_variables_and_no_credential(self):
        self.env["ON_ROLLBACK"] = stub("env_notifier", 'env > "$NOTIFY_NOTES.env"\n')
        secrets = {"GH_TOKEN": "ghp_fake_gh_token_for_tests", "GITHUB_TOKEN": "ghp_fake_github_token_for_tests", "AWS_SECRET_ACCESS_KEY": "fake/aws+secret/for/tests",
                   "AWS_ACCESS_KEY_ID": "AKIA" + "FAKEFAKEFAKEFAKE", "AWS_SESSION_TOKEN": "fake-session-for-tests", "AWS_PROFILE": "ci-runners"}
        p = self.rollback(lasts=2, LANG="C.UTF-8", NOTIFY_FLAVOUR="kept", **secrets)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        with open(self.notes + ".env") as fh:
            seen = dict(line.rstrip("\n").split("=", 1) for line in fh if "=" in line)
        for name, value in secrets.items():
            self.assertNotIn(name, seen, f"{name} reached the notifier")
        self.assertNotIn("SUPERCI_APP_TOKEN_CMD", seen)
        self.assertEqual({"PATH", "HOME", "LANG", "NOTIFY_FLAVOUR", "NOTIFY_NOTES"} - set(seen), set(), "the allowlist reaches it")
        self.assertEqual(seen["NOTIFY_FLAVOUR"], "kept")
        self.assertFalse(set(seen) - {"PATH", "HOME", "LANG", "PWD", "SHLVL", "_", "OLDPWD"} - {n for n in seen if n.startswith("NOTIFY_")}, seen.keys())

    def timed_notifier(self, body):
        """A notifier that stamps its start (NOTIFY_NOTES.start) and then runs body."""
        self.env["ON_ROLLBACK"] = stub("timed_notifier", 'date +%s.%N > "$NOTIFY_NOTES.start"\n' + body)
        return self.env["ON_ROLLBACK"]

    def started_to(self, t_end):
        with open(self.notes + ".start") as fh:
            return t_end - float(fh.read())

    def test_a_notifier_that_traps_term_is_killed_within_the_timeout_and_6_s(self):
        self.timed_notifier("trap '' TERM\n/bin/sleep 20\n")
        p = self.rollback(lasts=60, STOP_ON_ROLLBACK="1", NOTIFY_TIMEOUT="2")
        t_end = time.time()
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        self.assertLess(self.started_to(t_end), 2 + 6, "TERM is trapped, so KILL follows 5 s later")
        self.assertIn("ON_ROLLBACK failed", p.stdout)
        self.assertIn("timed out after 2 s", p.stdout)
        self.assertEqual([args for _, args in self.writes()], ["variable delete SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono"], "the rollback stands")

    def test_a_notifier_that_leaves_a_background_child_holding_its_output_does_not_hold_the_watch(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        self.timed_notifier(f"/bin/sleep 20 &\necho $! > {pidfile}\nexit 0\n")
        p = self.rollback(lasts=60, STOP_ON_ROLLBACK="1", NOTIFY_TIMEOUT="2")
        t_end = time.time()
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        self.assertLess(self.started_to(t_end), 2 + 6, "the child's open output must not make the watch wait for it")
        self.assertEqual(len(self.writes()), 1, "the rollback stands")
        with open(pidfile) as fh:
            pid = int(fh.read())
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    state = fh.read().rsplit(")", 1)[1].split()[0]
            except OSError:
                state = "Z"
            if state == "Z":
                break
            time.sleep(0.1)
        self.assertEqual(state, "Z", "the child the notifier left behind is killed with its group, not left running")

    def test_a_notifier_that_floods_its_output_is_bounded_in_time_and_memory(self):
        self.timed_notifier("exec yes\n")
        p = self.rollback_measured(STOP_ON_ROLLBACK="1", NOTIFY_TIMEOUT="2")
        self.assertEqual(p.returncode, 3, (p.stdout[:300], p.stderr[:300]))
        self.assertLess(self.started_to(p.t_end), 2 + 6)
        self.assertLess(p.maxrss, 100_000, f"the watch's biggest process held {p.maxrss} KiB: the notifier's output is not buffered")
        line = [l for l in p.stdout.splitlines() if "ON_ROLLBACK failed" in l]
        self.assertEqual(len(line), 1, p.stdout[:500])
        self.assertLess(len(line[0]), 400, "the log line holds only the first bytes")
        self.assertEqual(len(self.writes()), 1, "the rollback stands")

    def test_the_log_scrubs_every_kind_of_token_the_gate_or_the_notifier_prints(self):
        pat = "github_pat_" + "11AAAAAAA0_fakefakefakefake"
        jwt = "eyJ" + "hbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.fakesignaturefake"
        akia = "AKIA" + "FAKEFAKEFAKEFAKE"
        asia = "ASIA" + "FAKEFAKEFAKEFAKE"
        said = f"{pat} {jwt} {akia} {asia}"
        p = self.rollback(gate=f"print('canary FAIL: stub {said}')\nraise SystemExit(3)\n", lasts=2, NOTIFY_EXIT="7", NOTIFY_SAYS=said)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("ON_ROLLBACK failed (exit 7)", p.stdout, "the notifier's own output is in the log, scrubbed")
        seen = p.stdout + p.stderr + "".join(line for _, line in self.calls())
        for secret in (pat, jwt, akia, asia, pat[:20], jwt[:25]):
            self.assertNotIn(secret, seen)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("<token>", self.calls()[0][1], "the summary the notifier got is scrubbed too")

    def test_stop_on_rollback_checks_the_tick_s_other_jobs_before_it_exits_3(self):
        self.stateful_jobs()
        with open(self.env["JOBS_FILE"], "w") as fh:
            fh.write('["job-a","job-b"]')
        seen = os.path.join(self.tmp, "gate-jobs")
        gate = (f"import sys\njob = sys.argv[sys.argv.index('job') + 1]\nopen({seen!r}, 'a').write(job + '\\n')\n"
                "if job == 'job-a':\n    print('canary FAIL: stub')\n    raise SystemExit(3)\nprint('canary keep')\n")
        p = self.rollback(gate=gate, lasts=60, jobs=("job-a", "job-b"), STOP_ON_ROLLBACK="1")
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        with open(seen) as fh:
            self.assertEqual(fh.read().split(), ["job-a", "job-b"], "the second job was checked in the tick that rolled the first back")
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("job-a", self.calls()[0][1])
        self.assertEqual([args for _, args in self.writes()], ['variable set SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono --body ["job-b"]'])

    def test_stop_on_rollback_also_rolls_back_a_second_job_of_the_same_tick(self):
        self.stateful_jobs()
        with open(self.env["JOBS_FILE"], "w") as fh:
            fh.write('["job-a","job-b"]')
        p = self.rollback(lasts=60, jobs=("job-a", "job-b"), STOP_ON_ROLLBACK="1")
        self.assertEqual(p.returncode, 3, (p.stdout, p.stderr))
        self.assertEqual(len(self.calls()), 2, "both rollbacks were told")
        self.assertFalse(os.path.exists(self.env["JOBS_FILE"]), "both are off superci")

    def test_a_job_another_watch_already_took_out_of_the_variable_is_not_this_watch_s_rollback(self):
        self.other_on_reads()  # the probe (1) and the tick's read (2) list the job; the rollback's re-read (3) and later reads do not
        p = self.rollback(lasts=4, STOP_ON_ROLLBACK="1", OTHER_FROM="3")
        self.assertEqual(p.returncode, 0, "nothing was rolled back here, so STOP_ON_ROLLBACK does not end the watch")
        self.assertEqual(self.calls(), [], "and nobody is told of a rollback that was not made")
        self.assertEqual(self.writes(), [], "no write: the variable lists the other job only")
        self.assertIn("verify-tools is no longer in SUPERCI_JOBS", p.stdout)
        self.assertNotIn("SUPERCI_JOBS was", p.stdout)

    def test_no_on_rollback_changes_nothing(self):
        del self.env["ON_ROLLBACK"]
        p = self.rollback()
        self.assertEqual((p.returncode, self.calls()), (0, []), (p.stdout, p.stderr))
        self.assertIn("SUPERCI_JOBS was", p.stdout)


class CanaryTokenLifetime(CanaryTree):
    """The variables token as the listener hands it out: it may expire 10 minutes after the ask. A virtual clock (the date and sleep stubs) moves the
    canary through ticks 600 s apart in no real time, and the listener stub numbers its tokens (ghs_vars_N), each valid for 600 s of that clock."""

    def setUp(self):
        super().setUp()
        self.clock = os.path.join(self.tmp, "clock")
        self.toks = os.path.join(self.tmp, "toks")
        os.makedirs(self.toks)
        for name, body in {
            "date": 'off=$(cat "$VCLOCK" 2>/dev/null || echo 0)\n[ "$1 $2" = "-u +%s" ] && { echo $(( $(/bin/date +%s) + off )); exit 0; }\nexec /bin/date "$@"\n',
            "sleep": 'if [ -n "${NO_ADVANCE-}" ]; then exec /bin/sleep 1; fi\necho $(( $(cat "$VCLOCK" 2>/dev/null || echo 0) + ${1%%[!0-9]*} )) > "$VCLOCK"\n',
        }.items():
            path = os.path.join(self.bin, name)
            with open(path, "w") as fh:
                fh.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        shebang, first, rest = body.split("\n", 2)
        first = shebang + "\n" + first
        # A variables token is refused (401) once its 600 s are up on the virtual clock, or when it is listed in dead (any call) or deadwrite (a write).
        check = """case "${GH_TOKEN-}" in ghs_vars_*)
  now=$(( $(/bin/date +%s) + $(cat "$VCLOCK" 2>/dev/null || echo 0) ))
  if [ "$now" -ge "$(cat "$TOKS/exp.$GH_TOKEN" 2>/dev/null || echo 0)" ] || grep -qx "$GH_TOKEN" "$TOKS/dead" 2>/dev/null; then echo "gh: Bad credentials (HTTP 401)" >&2; exit 1; fi
  case "$*" in variable*) if grep -qx "$GH_TOKEN" "$TOKS/deadwrite" 2>/dev/null; then echo "gh: Bad credentials (HTTP 401)" >&2; exit 1; fi ;; esac ;;
esac
case "$*" in *actions/variables/SUPERCI_JOBS*) if [ -n "${FORBID_READ_FOR-}" ] && [ "${GH_TOKEN-}" = "$FORBID_READ_FOR" ]; then echo "gh: Resource not accessible by integration (HTTP 403)" >&2; exit 1; fi ;; esac"""
        with open(gh, "w") as fh:
            fh.write(first + "\n" + check + "\n" + rest)
        listener = stub("lifetime_listener", """scope=${SUPERCI_TOKEN_SCOPE:-actions}
echo "$scope" >> "$TOKS/asks"
if [ "$scope" = variables ]; then
  n=$(($(cat "$TOKS/n" 2>/dev/null || echo 0)+1)); echo $n > "$TOKS/n"
  if [ -n "${REFUSE_AFTER-}" ] && [ $n -gt "$REFUSE_AFTER" ]; then printf 'the superci App installation lacks the repository permission "actions_variables: write"\\n422\\n'; exit 0; fi
  now=$(( $(/bin/date +%s) + $(cat "$VCLOCK" 2>/dev/null || echo 0) ))
  echo $((now + 600)) > "$TOKS/exp.ghs_vars_$n"
  printf '{"token":"ghs_vars_%s","expires":"2999-01-01T00:00:00Z"}\\n200\\n' $n
else
  printf '{"token":"@APP@","expires":"2999-01-01T00:00:00Z"}\\n200\\n'
fi
""".replace("@APP@", APP_TOKEN))
        self.env.update(SUPERCI_APP_TOKEN_CMD=listener, VCLOCK=self.clock, TOKS=self.toks)

    def mark(self, name, *tokens):
        with open(os.path.join(self.toks, name), "w") as fh:
            fh.write("".join(t + "\n" for t in tokens))

    def asks(self, scope="variables"):
        with open(os.path.join(self.toks, "asks")) as fh:
            return fh.read().split().count(scope)

    def test_a_token_ten_minutes_from_expiry_at_the_ask_is_not_used_past_it(self):
        # Three ticks (at once, then 600 s apart): a token kept longer than 600 s (the listener's reserve) is expired at the next tick and answers 401.
        p = self.rollback(gate="print('canary keep')\nraise SystemExit(0)\n", lasts=1500)
        self.assertNotIn("SUPERCI_JOBS unread", p.stdout, "a tick read SUPERCI_JOBS with an expired token")
        self.assertEqual(p.stdout.count("canary keep"), 3, p.stdout)
        reads = [tok for tok, args in self.gh_calls() if "actions/variables/SUPERCI_JOBS" in args]
        # The first read is the start's probe; the first tick follows at once and may share its token (asked 0 s before). Each later tick is 600 s on.
        ticks = reads[1:]
        self.assertEqual(len(ticks), 3, reads)
        self.assertEqual(len(set(ticks)), len(ticks), "each tick, 600 s apart, reads with a token asked for since the last: " + str(reads))
        self.assertNotIn("ghs_vars_", p.stdout + p.stderr)

    def test_a_401_on_the_read_drops_the_token_asks_again_and_reads_with_the_fresh_one(self):
        self.mark("dead", "ghs_vars_1")
        p = self.rollback(gate="print('canary keep')\nraise SystemExit(0)\n", NO_ADVANCE="1")
        self.assertNotIn("SUPERCI_JOBS unread", p.stdout, (p.stdout, p.stderr))
        self.assertIn("canary keep", p.stdout)
        reads = [tok for tok, args in self.gh_calls() if "actions/variables/SUPERCI_JOBS" in args]
        self.assertEqual(reads[:2], ["ghs_vars_1", "ghs_vars_2"], "the refused token is replaced once, and the fresh one is kept")
        self.assertEqual(set(reads[2:]), {"ghs_vars_2"})

    def test_a_401_on_the_rollbacks_write_asks_again_and_writes_with_the_fresh_token(self):
        self.mark("deadwrite", "ghs_vars_1")
        p = self.rollback(NO_ADVANCE="1")
        self.assertNotIn("ROLLBACK FAILED", p.stdout, (p.stdout, p.stderr))
        self.assertEqual([tok for tok, _ in self.writes()], ["ghs_vars_1", "ghs_vars_2"], "one failed write on the old token, then the fresh one")
        self.assertIn("SUPERCI_JOBS was", p.stdout)

    def test_the_failure_line_names_a_fresh_token_github_refused(self):
        self.mark("deadwrite", "ghs_vars_1", "ghs_vars_2")
        p = self.rollback(NO_ADVANCE="1")
        self.assertIn("ROLLBACK FAILED: GitHub refused the write with a fresh variables token (gh: Bad credentials (HTTP 401))", p.stdout, (p.stdout, p.stderr))
        self.assertEqual([tok for tok, _ in self.writes()][:2], ["ghs_vars_1", "ghs_vars_2"])

    def test_the_failure_line_names_a_listener_that_would_not_give_a_new_token(self):
        self.mark("deadwrite", "ghs_vars_1")
        p = self.rollback(NO_ADVANCE="1", REFUSE_AFTER="1")
        self.assertIn("ROLLBACK FAILED: GitHub refused the write with the variables token (gh: Bad credentials (HTTP 401)), which may have expired, and the listener would not give a new one", p.stdout, (p.stdout, p.stderr))
        self.assertIn("actions_variables: write", p.stdout, "with the listener's own reason")
        self.assertEqual([tok for tok, _ in self.writes()][:1], ["ghs_vars_1"])

    def test_the_failure_line_names_a_listener_that_gave_no_token_at_all(self):
        p = self.rollback(NO_ADVANCE="1", REFUSE_AFTER="0", VT_TTL="0")
        self.assertNotIn("ghs_", p.stdout)
        self.assertEqual(self.writes(), [])
        p = subprocess.run(["bash", self.tree(), "unset"], env=dict(self.env, REFUSE_AFTER="0"), capture_output=True, text=True, timeout=60)
        self.assertIn("ROLLBACK FAILED: the listener would not give a variables token", p.stdout, (p.stdout, p.stderr))

    def notifier(self, **extra):
        self.notes = os.path.join(self.tmp, "notes")
        self.env.update(NOTIFY_NOTES=self.notes, ON_ROLLBACK=stub("notifier", 'printf \'%s\\t%s\\n\' "$#" "$1" >> "$NOTIFY_NOTES"\n'), **extra)

    def calls(self):
        if not os.path.exists(self.notes):
            return []
        with open(self.notes) as fh:
            return [tuple(line.rstrip("\n").split("\t", 1)) for line in fh if line.strip()]

    def test_a_no_check_streak_of_3_ticks_notifies_once(self):
        # Four ticks 600 s apart on the virtual clock, the gate crashing on each: the 3rd notifies, the 4th does not repeat it.
        self.notifier()
        p = self.rollback(gate="import sys\nprint('Traceback: boom')\nsys.exit(1)\n", lasts=2000)
        self.assertEqual(p.stdout.count("NO CHECK (the gate failed"), 4, (p.stdout, p.stderr))
        calls = self.calls()
        self.assertEqual(len(calls), 1, (calls, p.stdout))
        argc, line = calls[0]
        self.assertEqual(argc, "1")
        self.assertIn("verify-tools", line)
        self.assertIn("3 ticks", line)
        self.assertIn("the gate failed: Traceback: boom", line, "why")
        self.assertEqual(self.writes(), [], "no verdict rolls nothing back")

    def test_a_check_between_no_checks_starts_the_streak_over(self):
        self.notifier()
        n = os.path.join(self.tmp, "ticks")
        gate = f"import sys\nk = int(open({n!r}).read() or 0) + 1 if __import__('os').path.exists({n!r}) else 1\nopen({n!r}, 'w').write(str(k))\nif k == 3:\n    print('canary keep')\n    sys.exit(0)\nsys.exit(1)\n"
        p = self.rollback(gate=gate, lasts=3000)
        self.assertEqual(p.stdout.count("NO CHECK (the gate failed"), 4, (p.stdout, p.stderr))
        self.assertIn("canary keep", p.stdout)
        self.assertEqual(self.calls(), [], "2 no-checks, a check, 2 no-checks: never 3 running")

    def test_a_rollback_followed_by_four_ticks_gives_exactly_one_notice(self):
        # The watch's own rollback leaves SUPERCI_JOBS unset: the 4 ticks after it are not 4 failures to check.
        self.notifier()
        p = self.rollback(lasts=2500)
        calls = self.calls()
        self.assertEqual(len(calls), 1, (calls, p.stdout))
        self.assertIn("rolled verify-tools back", calls[0][1])
        self.assertEqual(p.stdout.count("SUPERCI_JOBS unset, nothing to check"), 4, (p.stdout, p.stderr))

    def test_a_deliberate_unset_is_not_a_streak_of_no_checks(self):
        self.notifier()
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        with open(gh, "w") as fh:
            fh.write(body.replace('case "$*" in\n', 'case "$*" in\n  *actions/variables/SUPERCI_JOBS*) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;\n', 1))
        p = self.rollback(gate="raise SystemExit(0)\n", lasts=2500)
        self.assertEqual(self.calls(), [], "a variable someone deleted on purpose (`canary.sh unset`) is not a watch that cannot check")
        self.assertEqual(p.stdout.count("SUPERCI_JOBS unset, nothing to check"), 5, (p.stdout, p.stderr))

    def test_an_unreadable_variable_still_counts_as_no_check(self):
        self.notifier()
        self.other_on_reads()  # the start's probe answers, every read after it is a 502
        p = self.rollback(gate="raise SystemExit(0)\n", lasts=2000, FAIL_FROM="2")
        self.assertEqual(p.stdout.count("SUPERCI_JOBS unread, no check"), 4, (p.stdout, p.stderr))
        calls = self.calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("3 ticks", calls[0][1])

    def test_a_job_that_leaves_the_list_starts_its_streak_over(self):
        # Ticks 1 and 2: the gate crashes (2 no-checks). Tick 3: the variable lists another job only. Ticks 4 and 5: the gate crashes again.
        self.notifier()
        self.other_on_reads()
        p = self.rollback(gate="import sys\nprint('Traceback: boom')\nsys.exit(1)\n", lasts=2500, OTHER_FROM="4", OTHER_TO="4")
        self.assertEqual(p.stdout.count("NO CHECK (the gate failed"), 4, (p.stdout, p.stderr))
        self.assertEqual(self.calls(), [], "2 no-checks, a tick with the job off the list, 2 no-checks: never 3 running")

    def test_a_streak_with_no_variables_token_says_why(self):
        self.notifier()
        p = self.rollback(gate="raise SystemExit(0)\n", lasts=1500, REFUSE_AFTER="0", VT_TTL="0")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        calls = self.calls()
        self.assertEqual(len(calls), 1, (calls, p.stdout, p.stderr))
        self.assertIn("no GitHub App token", calls[0][1])

    def test_an_exit_2_of_the_gate_is_no_check_and_says_why(self):
        p = self.rollback(gate="import sys\nprint('refusing: no GitHub App token for contents (the listener lacks it). ghs_leak_in_text', file=sys.stderr)\nsys.exit(2)\n")
        self.assertIn("NO CHECK (the gate refused: refusing: no GitHub App token for contents", p.stdout, (p.stdout, p.stderr))
        self.assertIn("(exit 2,", p.stdout)
        self.assertNotIn("ghs_leak_in_text", p.stdout, "a token-shaped word is scrubbed")
        self.assertEqual(self.writes(), [], "a refusal rolls nothing back")

    def test_a_watch_that_cannot_read_SUPERCI_JOBS_does_not_start(self):
        # An old listener answers the read token for scope=variables, and every read of the variable with it is refused (403).
        old = TOKEN_OK
        ran = os.path.join(self.tmp, "gate-ran")
        gate = f"open({ran!r}, 'w').close()\nraise SystemExit(0)\n"
        p = self.rollback(gate=gate, SUPERCI_APP_TOKEN_CMD=old, FORBID_READ_FOR=APP_TOKEN, NO_ADVANCE="1")
        self.assertEqual(p.returncode, 2, (p.stdout, p.stderr))
        self.assertIn("refusing: SUPERCI_JOBS cannot be read with the variables token", p.stderr)
        self.assertFalse(os.path.exists(ran), "the gate was never run: the watch did not start")
        self.assertEqual(p.stdout, "", "and no tick was logged")

    def test_a_watch_whose_variable_is_simply_unset_starts(self):
        p = self.rollback(gate="raise SystemExit(0)\\n", NO_ADVANCE="1")
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        with open(gh, "w") as fh:
            fh.write(body.replace('case "$*" in\n', 'case "$*" in\n  *actions/variables/SUPERCI_JOBS*) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;\n', 1))
        p = self.rollback(gate="raise SystemExit(0)\\n", NO_ADVANCE="1")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("SUPERCI_JOBS unset, nothing to check", p.stdout)

    def test_under_the_personal_override_the_rollback_asks_the_app_once_and_does_not_wait_on_it(self):
        flaky = stub("flaky_listener", 'echo variables >> "$TOKS/asks"\nprintf "bad gateway\\n502\\n"\n')
        p = subprocess.run(["bash", self.tree(), "unset"], env=dict(self.env, SUPERCI_APP_TOKEN_CMD=flaky, SUPERCI_PERSONAL_TOKEN="1"), capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual(self.asks(), 1, "no retries: the personal fallback is not kept waiting on the App")
        self.assertEqual([tok for tok, _ in self.writes()], ["UNSET"])
        self.assertIn("personal-token exception SUPERCI_JOBS write", p.stderr)

    def test_a_hung_listener_delays_the_personal_fallback_by_seconds(self):
        hang = stub("hang_listener", 'echo variables >> "$TOKS/asks"\nexec /bin/sleep 120\n')
        start = time.time()
        p = subprocess.run(["bash", self.tree(), "unset"], env=dict(self.env, SUPERCI_APP_TOKEN_CMD=hang, SUPERCI_PERSONAL_TOKEN="1"), capture_output=True, text=True, timeout=400)
        self.assertLess(time.time() - start, 30, "one ask, bounded to 10 s")
        self.assertEqual((p.returncode, self.asks()), (0, 1), (p.stdout, p.stderr))
        self.assertEqual([tok for tok, _ in self.writes()], ["UNSET"])

    def test_without_the_override_the_rollback_still_retries_the_ask(self):
        flaky = stub("flaky_listener", 'echo variables >> "$TOKS/asks"\nprintf "bad gateway\\n502\\n"\n')
        p = subprocess.run(["bash", self.tree(), "unset"], env=dict(self.env, SUPERCI_APP_TOKEN_CMD=flaky), capture_output=True, text=True, timeout=120)
        self.assertEqual((p.returncode, self.asks()), (1, 3), (p.stdout, p.stderr))
        self.assertIn("ROLLBACK FAILED", p.stdout)


class TheRerouteHelper(Sandbox):
    def run_helper(self, *args, **extra):
        env = dict(self.env, SUPERCI_APP_TOKEN_CMD=TOKEN_SCOPED, **extra)
        return subprocess.run(["bash", os.path.join(HERE, "canary.sh"), *args], env=env, capture_output=True, text=True, timeout=60)

    def test_set_and_unset_write_SUPERCI_JOBS_on_the_variables_token(self):
        p = self.run_helper("set", '["test-go","verify-tools"]')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        p2 = self.run_helper("unset")
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        calls = self.gh_calls()
        self.assertEqual([args for tok, args in calls if args.startswith("variable ")],
                         ['variable set SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono --body ["test-go","verify-tools"]', "variable delete SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono"])
        self.assertEqual({tok for tok, _ in calls}, {VARS_TOKEN}, "the reads and both writes carry the variables token")
        self.assertNotIn(VARS_TOKEN, p.stdout + p.stderr + p2.stdout + p2.stderr)

    def test_set_and_unset_keep_the_variables_token_past_a_host_wrapper(self):
        self.run_helper("set", '["test-go"]')
        self.run_helper("unset")
        self.assert_app_calls_keep_the_token(VARS_TOKEN, "variable set")
        self.assert_app_calls_keep_the_token(VARS_TOKEN, "variable delete")
        self.assert_app_calls_keep_the_token(VARS_TOKEN, "actions/variables/SUPERCI_JOBS")
        self.assertEqual({keep for _, keep, _ in self.gh_envs()}, {"1"})

    def test_a_personal_set_does_not_ask_the_wrapper_to_keep_anything(self):
        self.run_helper("set", '["test-go"]', REFUSE_SCOPES="variables", SUPERCI_PERSONAL_TOKEN="1")
        writes = [c for c in self.gh_envs() if c[2].startswith("variable ")]
        self.assertTrue(writes)
        self.assertEqual({(tok, keep) for tok, keep, _ in writes}, {("UNSET", "UNSET")}, writes)

    def test_unset_of_an_unset_variable_is_not_a_failure(self):
        gh = os.path.join(self.bin, "gh")
        with open(gh) as fh:
            body = fh.read()
        with open(gh, "w") as fh:
            fh.write(body.replace('case "$*" in\n', 'case "$*" in\n  *actions/variables/SUPERCI_JOBS*) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;\n', 1))
        p = self.run_helper("unset")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "SUPERCI_JOBS already unset"), p)
        self.assertEqual([a for _, a in self.gh_calls() if a.startswith("variable ")], [], "nothing to delete")

    def test_a_value_that_is_not_a_list_of_job_names_is_refused_before_any_call(self):
        for bad in ('{"a":1}', "test-go", "[1]", ""):
            p = self.run_helper("set", bad)
            self.assertEqual(p.returncode, 2, (bad, p.stdout, p.stderr))
        self.assertEqual(self.gh_calls(), [])

    def test_a_refused_variables_token_refuses_loudly_unless_the_operator_allows_the_personal_one(self):
        p = self.run_helper("set", '["test-go"]', REFUSE_SCOPES="variables")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("ROLLBACK FAILED", p.stdout)
        self.assertIn("repository permission", p.stdout, "the listener's reason is shown")
        self.assertEqual(self.gh_calls(), [], "no call was made on any token")
        p = self.run_helper("set", '["test-go"]', REFUSE_SCOPES="variables", SUPERCI_PERSONAL_TOKEN="1")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertEqual([tok for tok, args in self.gh_calls() if args.startswith("variable set")], ["UNSET"])
        self.assertIn("personal-token exception SUPERCI_JOBS write", p.stderr)

    def test_the_helper_needs_neither_aws_nor_the_actions_token(self):
        # No aws on this PATH, and the stub gh first: /usr/bin holds the real gh, which this test must never run (review of #133:
        # a PATH of only system directories ran the real gh against the production repository, refused only by the fake token).
        ghonly = os.path.join(self.tmp, "ghonly")
        os.makedirs(ghonly)
        os.symlink(os.path.join(self.bin, "gh"), os.path.join(ghonly, "gh"))
        asks = os.path.join(self.tmp, "asks")
        p = self.run_helper("unset", SCOPE_ASKS=asks, PATH=ghonly + os.pathsep + "/usr/bin" + os.pathsep + "/bin")
        with open(asks) as fh:
            self.assertEqual(set(fh.read().split()), {"variables"}, "only the variables token was asked for")
        self.assertTrue(self.gh_calls(), "the helper's gh call reached the stub, not a real gh")


class NoTokenInTheNewPaths(Sandbox):
    def test_no_token_reaches_the_output_of_a_rollback_a_helper_or_a_refused_gate(self):
        self.env.update(SUPERCI_APP_TOKEN_CMD=TOKEN_SCOPED)
        outs = []
        for args, extra in ((("set", '["a"]'), {}), (("unset",), {"REFUSE_SCOPES": "variables"}), (("unset",), {"SUPERCI_PERSONAL_TOKEN": "1", "REFUSE_SCOPES": "variables"})):
            p = subprocess.run(["bash", os.path.join(HERE, "canary.sh"), *args], env=dict(self.env, **extra), capture_output=True, text=True, timeout=60)
            outs.append(p.stdout + p.stderr)
        leaky = stub("leaky", """printf '{"token":"ghs_leaked_in_a_refusal","expires":"2999-01-01T00:00:00Z"}\\n200\\n'\necho 'ssh: reset' >&2\nexit 255\n""")
        p = subprocess.run(["bash", os.path.join(HERE, "canary.sh"), "unset"], env=dict(self.env, SUPERCI_APP_TOKEN_CMD=leaky), capture_output=True, text=True, timeout=60)
        outs.append(p.stdout + p.stderr)
        self.assertIn("ROLLBACK FAILED", p.stdout)
        for out in outs:
            for token in (APP_TOKEN, VARS_TOKEN, LIMITS_TOKEN, "ghs_leaked_in_a_refusal"):
                self.assertNotIn(token, out)


class PersonalTokenExceptions(unittest.TestCase):
    def test_the_exceptions_the_code_makes_are_exactly_the_readmes(self):
        def read(*parts):
            try:
                with open(os.path.join(PULL, *parts)) as fh:
                    return fh.read()
            except FileNotFoundError:
                return ""

        readme = read("README.md")
        table = readme.partition("Personal-token exceptions")[2]
        documented = set(re.findall(r"^\| `([^`]+)` \|", table, re.M))
        keys = set(re.findall(r'^    "([^"]+)": \(', read("tools", "timeline", "apptoken.py").partition("EXCEPTIONS = {")[2].partition("\n}")[0], re.M))
        used = set(re.findall(r'exception="([^"]+)"', read("tools", "gate", "gate.py") + read("tools", "timeline", "timeline.py")))
        used |= set(re.findall(r'\bpersonal_fallback "([^"]+)"', read("tools", "gate", "canary.sh")))
        self.assertEqual(documented, {"SUPERCI_JOBS write"}, "the one personal-token exception is the rollback's write of SUPERCI_JOBS")
        self.assertNotRegex(read("tools", "gate", "canary.sh"), r"(?m)^\s*(?!#)[^#\n]*\bpersonal\s+[A-Z_]+\s+(api|variable)\b", "an old personal-token call site is left in canary.sh")
        self.assertEqual(keys, documented, "EXCEPTIONS in apptoken.py and the README differ")
        self.assertEqual(used, documented, "a call site uses an exception the README does not list, or the README lists one nothing uses")


# ---------------------------------------------------------------------------------------------------------------------
# A refusal in the middle of a command stops it; it is never a skipped run.
# ---------------------------------------------------------------------------------------------------------------------

# A listener that answers for its first OK_MINTS asks (each token lives 2 minutes, so every later use asks again) and then fails
# the way an ssh or Instance Connect flake does: the way a refresh in the middle of a long gate can.
FLAKY = """n=$(($(cat "$MINTS" 2>/dev/null || echo 0)+1)); echo $n > "$MINTS"
exp=$(date -u -d '+120 seconds' +%Y-%m-%dT%H:%M:%SZ)
if [ $n -le ${OK_MINTS:-0} ]; then printf '{"token":"@TOKEN@","expires":"%s"}\\n200\\n' "$exp"; exit 0; fi
if [ -n "${LEAK-}" ]; then printf '{"token":"@TOKEN@","expires":"%s"}\\n200\\n' "$exp"; fi
echo 'ssh: Connection timed out during banner exchange' >&2
exit 255
""".replace("@TOKEN@", APP_TOKEN)


class RefusalMidRun(Sandbox):
    def setUp(self):
        super().setUp()
        self.mints = os.path.join(self.tmp, "mints")
        self.flaky = stub("flaky", FLAKY)
        self.env.update(SUPERCI_APP_TOKEN_CMD=self.flaky, MINTS=self.mints, RUN_CREATED=T.iso(time.time() - 3600))

    def in_env(self, **more):
        saved, saved_auth = dict(os.environ), T.AUTH
        os.environ.clear()
        os.environ.update(self.env, **more)
        T.AUTH = T.apptoken.Auth()
        def restore():
            os.environ.clear()
            os.environ.update(saved)
            T.AUTH = saved_auth
        self.addCleanup(restore)

    def test_a_refresh_that_fails_in_the_middle_of_jobs_of_stops_the_command_and_skips_no_run(self):
        self.in_env(OK_MINTS="1")
        gh = T.GitHub("o/r", T.Cache(os.path.join(self.tmp, "cache")))
        try:
            got, raised = G.jobs_of(gh, [{"id": i} for i in range(1, 7)]), None
        except BaseException as e:  # noqa: BLE001
            got, raised = None, e
        self.assertIsNotNone(raised, f"the refusal was swallowed: {gh.skipped} of 6 runs recorded as skipped, jobs {got}")
        self.assertEqual(gh.skipped, [], "no run is skipped for want of a token")
        self.assertIsInstance(raised, T.apptoken.AppTokenRefused)
        self.assertNotIsInstance(raised, SystemExit, "a SystemExit is what every skip-this-run catch swallows")

    def test_a_refresh_that_fails_in_the_middle_of_a_timeline_compare_is_not_a_skipped_run(self):
        self.in_env(OK_MINTS="0")
        gh = T.GitHub("o/r", T.Cache(os.path.join(self.tmp, "cache")))
        try:
            got, raised = T.safe(lambda: gh.run_jobs(7), 7), None
        except BaseException as e:  # noqa: BLE001
            got, raised = None, e
        self.assertIsNotNone(raised, f"timeline.safe() turned the refusal into an empty run listing: {got}")

    def test_the_gate_exits_2_with_the_reason_when_the_refresh_fails_after_the_listing_was_read(self):
        # mints: the gate's start, the run listing's two reads; the fourth is the first run's jobs.
        self.in_env(OK_MINTS="3")
        err, out, code = io.StringIO(), io.StringIO(), None
        limits = os.path.join(self.tmp, "limits.tsv")
        with open(limits, "w") as fh:
            fh.write("lint-test-backend.yml\tverify-tools\t200\tx\n")
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                G.main(["--cache", os.path.join(self.tmp, "cache"), "job", "verify-tools", "--branch-glob", "main", "--limits", limits, "--superci-source", "github"])
        except SystemExit as e:
            code = e.code
        self.assertEqual(code, 2, (out.getvalue()[-400:], err.getvalue()[-400:]))
        self.assertIn("refusing: no GitHub App token", err.getvalue())
        self.assertNotIn("skipped", out.getvalue(), "no criteria were judged on a sample that lost runs")

    def canary_tree(self, gate_body):
        """canary.sh beside a gate.py that is a stub, so only the canary's own handling of an exit code is run."""
        root = os.path.join(self.tmp, "tree")
        os.makedirs(os.path.join(root, "gate"))
        os.makedirs(os.path.join(root, "timeline"))
        shutil.copy(os.path.join(HERE, "canary.sh"), os.path.join(root, "gate", "canary.sh"))
        shutil.copy(os.path.join(HERE, "..", "timeline", "apptoken.py"), os.path.join(root, "timeline", "apptoken.py"))
        shutil.copy(os.path.join(HERE, "..", "timeline", "timeline.py"), os.path.join(root, "timeline", "timeline.py"))
        with open(os.path.join(root, "gate", "gate.py"), "w") as fh:
            fh.write(gate_body)
        return os.path.join(root, "gate", "canary.sh")

    def test_a_gate_that_refuses_does_not_send_a_job_back(self):
        script = self.canary_tree("import sys\nprint('refusing: no GitHub App token (stub)', file=sys.stderr)\nsys.exit(2)\n")
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2))
        env = dict(self.env, EVERY="600", LOG=self.tmp, OK_MINTS="100", APP_REMAINING="4000")
        p = subprocess.run(["bash", script, "2026-11-27T00:00:00Z", until, "verify-tools"], env=env, capture_output=True, text=True, timeout=120)
        self.assertIn("(exit 2,", p.stdout, (p.stdout, p.stderr))
        self.assertNotIn("SUPERCI_JOBS was", p.stdout, "remove() ran")
        self.assertEqual([a for _, a in self.gh_calls() if a.startswith("variable")], [], "the variable was edited")


class NoTokenInAMessage(Sandbox):
    def setUp(self):
        super().setUp()
        self.mints = os.path.join(self.tmp, "mints")
        self.env.update(SUPERCI_APP_TOKEN_CMD=stub("flaky", FLAKY), MINTS=self.mints, LEAK="1")
        self.tmpdir = os.path.join(self.tmp, "tmpdir")
        os.makedirs(self.tmpdir)

    def canary(self, **extra):
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2))
        env = dict(self.env, EVERY="600", LOG=self.tmp, TMPDIR=self.tmpdir, **extra)
        p = subprocess.run(["bash", os.path.join(HERE, "canary.sh"), "2026-11-27T00:00:00Z", until, "verify-tools"], env=env, capture_output=True, text=True, timeout=120)
        return p

    def test_ssh_failing_after_curl_printed_a_token_puts_no_token_in_the_refusal(self):
        self.env["OK_MINTS"] = "0"
        p = subprocess.run([sys.executable, "-B", os.path.join(HERE, "..", "timeline", "apptoken.py")], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p)
        self.assertNotIn("ghs_", p.stdout + p.stderr)
        self.assertIn("exit 255", p.stderr, "the refusal still says what failed")

    def test_the_canary_log_holds_no_token_when_the_refresh_of_a_tick_fails_that_way(self):
        p = self.canary(OK_MINTS="1")  # the start's mint answers; the tick's prints a token and then fails
        self.assertIn("no GitHub App token, no check", p.stdout, (p.stdout, p.stderr))
        self.assertNotIn("ghs_", p.stdout + p.stderr)
        self.assertNotIn("ghs_", "".join(open(os.path.join(self.tmp, f)).read() for f in os.listdir(self.tmp) if f.startswith("canary-")))

    def test_the_canary_log_holds_no_token_when_the_start_is_refused_that_way(self):
        p = self.canary(OK_MINTS="0")
        self.assertEqual(p.returncode, 2, (p.stdout, p.stderr))
        self.assertNotIn("ghs_", p.stdout + p.stderr)

    def test_the_temp_file_is_removed_after_a_refusal(self):
        self.canary(OK_MINTS="0")
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_the_temp_file_is_removed_when_the_watch_is_killed(self):
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        env = dict(self.env, EVERY="600", LOG=self.tmp, TMPDIR=self.tmpdir, OK_MINTS="100")
        p = subprocess.Popen(["bash", os.path.join(HERE, "canary.sh"), "2026-11-27T00:00:00Z", until, "verify-tools"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 30
        while not self.gh_calls() and time.time() < deadline:  # the watch is in its loop once it has read SUPERCI_JOBS
            time.sleep(0.1)  # a bounded wait on a condition (the watch has started), not a fixed delay
        self.assertTrue(os.listdir(self.tmpdir), "the watch made no temp file to remove")
        p.terminate()
        p.communicate(timeout=30)
        self.assertEqual(os.listdir(self.tmpdir), [], "a killed watch left its temp file")


# ---------------------------------------------------------------------------------------------------------------------
# Failing tests: a superci failure whose tests are red on Blacksmith's main too is not superci's regression.
# ---------------------------------------------------------------------------------------------------------------------

STAMP = "2026-11-27T10:00:00.0000000Z "


def unit_log(*fails, file="src/a.test.ts", exit_line=True, exit_code=1, reported=None, errors=0, stopped=None, unhandled=False, summary=True):
    """What a unit-tests job's log holds for one test file: scripts/verify/test-files.ts's header, bun's lines and summary (` N fail`, ` N error`),
    its verdict on the file (`exited N`, or `was stopped at <limit>`)."""
    lines = [f"== bun test --isolate {file}", "bun test v1.3.0", "(pass) suite > fine [0.10ms]"]
    if unhandled:
        lines += ["# Unhandled error between tests", "-------------------------------", "error: boom", "-------------------------------"]
    lines += [f"(fail) {f} [12.50ms]" for f in fails]
    n = len(fails) if reported is None else reported
    if (n or errors) and summary:
        lines += [" 1 pass"] + ([f" {n} fail"] if n else []) + ([f" {errors} error{'s' if errors != 1 else ''}"] if errors else []) + [" 3 expect() calls", f"Ran {n + 1} tests across 1 file. [50.00ms]"]
    if stopped:
        lines.append(f"test-files: {file} was stopped at {stopped}")
    elif exit_line:
        lines.append(f"test-files: {file} exited {exit_code}")
    return "\n".join(STAMP + l for l in lines) + "\n"


def integration_log(target, *fails, exit_code=1, watchdog=False, crash=None, reported=None, summary=True):
    """What an integration shard's log holds for one failed target (testRunner.ts, INTEGRATION_QUIET_PASSING=1; targetReports.ts's list)."""
    n = len(fails) if reported is None else reported
    lines = ["[integration] Target 1/2 finished in 3.0s (exit 0): src/integration/ok.integration.ts",
             f"[integration] ── target 2/2 (worker 1, 9.0s, exit {exit_code}): {target}", "bun test v1.3.0", *(f"(fail) {f} [5001.00ms]" for f in fails),
             *([" 1 pass", f" {n} fail", f"Ran {n + 1} tests across 1 file. [50.00ms]"] if n and summary else []), "[integration] ── end target 2/2"]
    if watchdog:
        lines.insert(3, f"[integration] Target hung past its watchdog and was killed: {target}")
    lines += [f"[integration] Target failed with exit code {exit_code}: {target}", "[integration] 1 integration target(s) failed:", f" - {target} (exit code {exit_code})"]
    if crash:
        lines.append(f"[integration] Integration runner crashed: {crash}")
    return "\n".join(STAMP + l for l in lines) + "\n"


class LogGitHub:
    """GitHub for cmd_job with logs: the jobs of each run, the log of each job, and every log read."""
    jobs, logs, reads, extra_calls = {}, {}, [], []

    def __init__(self, repo, cache):
        self.repo, self.calls, self.cache = repo, 0, cache

    def run_jobs(self, run_id, attempts="latest", fresh=False):
        self.calls += 1
        return list(LogGitHub.jobs[run_id])

    def api(self, path, keep=True, raw=False):
        self.calls += 1
        if m := re.fullmatch(r"actions/jobs/(\d+)/logs", path):
            LogGitHub.reads.append(int(m.group(1)))
            if int(m.group(1)) not in LogGitHub.logs:
                raise SystemExit(f"gh api {path}: HTTP 404: Not Found (logs expired)")
            return LogGitHub.logs[int(m.group(1))]
        LogGitHub.extra_calls.append(path)
        return {"head_sha": "abc"}


NOW = T.ts("2026-12-01T12:00:00Z")


def tj(jid, run, conclusion, fleet, name, log=None, steps=None, when=None):
    """A REST job of a test run; `when` is how long before NOW it was created. Its log (None: GitHub has none) is registered."""
    at = NOW - (when if when is not None else (1800 if fleet == "superci" else 10 * 3600))
    j = gh_job(jid, run, 1, conclusion, at, at + 2, at + 90, fleet=fleet, name=name, sha=f"sha{jid}", branch="ci/load-1" if fleet == "superci" else "main")
    j["steps"] = steps or []
    if log is not None:
        LogGitHub.logs[jid] = log
    return j


class FailingHarness:
    """cmd_job over a canned GitHub whose jobs have logs, for the test classes below."""
    job = "unit-tests"
    workflow = "lint-test-backend.yml"

    def setUp(self):
        LogGitHub.logs, LogGitHub.reads = {}, []

    def run_gate(self, runs, extra=(), records=None, now=NOW, cache=None):
        """runs: [(run id, branch, run conclusion, [REST jobs][, event])]. Returns (code, output)."""
        LogGitHub.jobs, LogGitHub.extra_calls = {}, []
        listing = []
        for rid, branch, conclusion, jobs, *event in runs:
            for j in jobs:
                j["run_id"] = rid
            LogGitHub.jobs[rid] = jobs
            listing.append({"id": rid, "created_at": jobs[0]["created_at"], "head_branch": branch, "conclusion": conclusion, "event": event[0] if event else "push"})
        saved = (G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events, G.time.time)
        G.T.GitHub, G.runs_of, G.time.time = LogGitHub, lambda gh, wf, lo, hi: listing, lambda: now
        G.T.gather = lambda *a, **k: {}
        G.T.build = lambda j, ev: type("TL", (), {"wall": 1.0, "unexplained": 0.5})()
        G.T.listener_events = lambda profile, lo, hi, where=None: records or []
        try:
            with tempfile.TemporaryDirectory() as d:
                limits = os.path.join(d, "limits.tsv")
                with open(limits, "w") as fh:
                    fh.write(f"{self.workflow}\t{self.job}\t200\tx\n")
                since = [] if "--since" in extra else ["--since", T.iso(now - 7200)]
                a = G.build_parser().parse_args(["--cache", cache or d, "job", self.job, "--workflow", self.workflow, "--branch-glob", "ci/*", "--limits", limits,
                                                 "--superci-source", "events" if records is not None else "github", *since, *extra])
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = a.fn(a)
                return code, buf.getvalue()
        finally:
            G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events, G.time.time = saved

    def baseline(self, red=(), n=8):
        """Blacksmith's side: n green main runs and, for each log in `red`, a failed main run. [(run, branch, conclusion, jobs)]."""
        out = [(5000 + i, "main", "success", [tj(5000 + i, 0, "success", "blacksmith", f"{self.job} (1)")]) for i in range(n)]
        for i, log in enumerate(red):
            out.append((6000 + i, "main", "failure", [tj(6000 + i, 0, "failure", "blacksmith", f"{self.job} (2)", log)]))
        return out

    def superci(self, n=5, failed=()):
        """n green superci runs and, for each (log, steps) of `failed`, a failed one: runs 9000+."""
        out = [(8000 + i, "ci/load-1", "success", [tj(8000 + i, 0, "success", "superci", f"{self.job} (1)")]) for i in range(n)]
        for i, f in enumerate(failed):
            log, steps = f if isinstance(f, tuple) else (f, None)
            out.append((9000 + i, "ci/load-1", "failure", [tj(9000 + i, 0, "failure", "superci", f"{self.job} (1)", log, steps)]))
        return out


    def beyond(self, red_log, sup_log, why, steps=None, conclusion="failure", base_red=None):
        """A superci failure whose log names a test red on main too, but that failed in a way those tests do not explain: it counts, and says why."""
        runs = self.baseline(red=[base_red or red_log])
        runs += [(8000 + i, "ci/load-1", "success", [tj(8000 + i, 0, "success", "superci", f"{self.job} (1)")]) for i in range(5)]
        runs += [(9000, "ci/load-1", conclusion, [tj(9000, 0, conclusion, "superci", f"{self.job} (1)", sup_log, steps)])]
        code, out = self.run_gate(runs)
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn(f"counted, failed beyond its named tests (fail closed): run 9000: {why}", out)
        self.assertNotIn("excluded (red on Blacksmith main too)", out)


class FailingTests(FailingHarness, unittest.TestCase):
    """The failures row of a job with a test-name source (unit-tests): what it counts, excludes and prints."""

    def test_a_superci_failure_whose_test_is_red_on_blacksmith_main_in_the_window_is_excluded_and_printed(self):
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > stampDoubles")]))
        self.assertRegex(out, r"failures \(superci\)\s+0 of 6")
        self.assertIn("excluded (red on Blacksmith main too): src/a.test.ts :: suite > stampDoubles (1 Blacksmith failure: flaky?) in 9000", out)
        self.assertIn("red on Blacksmith main in runs 6000", out)
        self.assertRegex(out, r"1 more failed only on tests red on Blacksmith main too")

    def test_a_superci_failure_whose_test_is_green_on_blacksmith_main_counts(self):
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > newlyBroken")]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, green on Blacksmith main: src/a.test.ts :: suite > newlyBroken in 9000", out)
        self.assertNotIn("excluded (red on Blacksmith main too)", out)

    def test_a_failure_with_one_red_and_one_green_test_counts(self):
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > stampDoubles", "suite > newlyBroken")]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, green on Blacksmith main: src/a.test.ts :: suite > newlyBroken in 9000", out)

    def test_a_failure_whose_tests_cannot_be_read_counts_and_says_why(self):
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[None]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, failing tests unreadable (fail closed): run 9000: log not read", out)
        self.assertIn("HTTP 404", out)

    def test_a_log_that_names_no_test_counts_and_says_so(self):
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=["2026-11-27T10:00:00.0000000Z the runner lost its machine\n"]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("names no failing test", out)

    def test_a_job_that_failed_before_its_tests_counts_with_no_log_read(self):
        steps = [{"name": "Run tests", "conclusion": "success"}, {"name": "Record this shard's coverage", "conclusion": "failure"}]
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[(unit_log("suite > stampDoubles"), steps)]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, no test failed: run 9000: failed outside the 'Run tests' step, in 'Record this shard's coverage'", out)
        self.assertNotIn(9000, LogGitHub.reads)

    def test_with_no_blacksmith_main_failure_in_the_window_every_failure_counts(self):
        code, out = self.run_gate(self.baseline() + self.superci(failed=[unit_log("suite > stampDoubles")]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("0 main runs ended red", out)

    def test_a_blacksmith_main_failure_before_the_window_or_on_another_branch_excludes_nothing(self):
        base = self.baseline()
        old = tj(6100, 0, "failure", "blacksmith", f"{self.job} (2)", unit_log("suite > stampDoubles"), when=40 * 3600)
        other = tj(6101, 0, "failure", "blacksmith", f"{self.job} (2)", unit_log("suite > stampDoubles"), when=3600)
        base += [(6100, "main", "failure", [old]), (6101, "ci/feature", "failure", [other])]
        code, out = self.run_gate(base + self.superci(failed=[unit_log("suite > stampDoubles")]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")

    def test_a_second_check_reads_no_log_again(self):
        with tempfile.TemporaryDirectory() as cache:
            runs = lambda: self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > stampDoubles")])
            self.run_gate(runs(), cache=cache)
            first = sorted(LogGitHub.reads)
            LogGitHub.reads.clear()
            code, out = self.run_gate(runs(), cache=cache)
        self.assertEqual(first, [6000, 9000])
        self.assertEqual(LogGitHub.reads, [], "a finished job's names are kept")
        self.assertIn("excluded (red on Blacksmith main too)", out)

    def test_a_check_reads_no_more_logs_than_its_budget_and_what_is_not_read_counts(self):
        code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > stampDoubles")]), extra=["--max-test-reads", "0"])
        self.assertEqual(LogGitHub.reads, [], "no log was read past the budget of 0")
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("--max-test-reads", out)

    def test_a_record_is_matched_to_its_rest_job_and_its_log_read(self):
        rec = record("gF", 1, 30, "failure", run=9000, name=f"{self.job} (1)", workflow=self.workflow, branch="ci/load-1")
        rec["runner"] = "superci-i-1"
        recs = [record(f"g{i}", 1, 81, run=8000 + i, name=f"{self.job} (1)", workflow=self.workflow, branch="ci/load-1") for i in range(5)] + [rec]
        rest = tj(9000, 9000, "failure", "superci", f"{self.job} (1)", unit_log("suite > stampDoubles"))
        shift = NOW - 1800 - 1_000_000.0
        rec_t = lambda e: dict(e, t=NOW, **{k: T.iso(T.ts(e[k]) + shift) for k in ("queue_time", "start_time", "finish_time") if e.get(k)})
        done = T.ts(rec_t(rec)["finish_time"])
        rest.update(created_at=T.iso(done - 33), started_at=T.iso(done - 30), completed_at=T.iso(done))
        runs = self.baseline(red=[unit_log("suite > stampDoubles")]) + [(9000, "ci/load-1", "failure", [rest])]
        LogGitHub.logs[9000] = unit_log("suite > stampDoubles")
        code, out = self.run_gate(runs, records=[rec_t(e) for e in recs])
        self.assertRegex(out, r"failures \(superci\)\s+0 of 6")
        self.assertIn("excluded (red on Blacksmith main too): src/a.test.ts :: suite > stampDoubles (1 Blacksmith failure: flaky?) in 9000", out)


    def test_a_red_cluster_that_excused_superci_failures_leaves_blacksmith_s_rate_so_the_allowance_does_not_grow(self):
        red = unit_log("suite > stampDoubles")
        failed = [red, red, unit_log("suite > newlyBroken"), unit_log("suite > alsoBroken")]
        code, out = self.run_gate(self.baseline(red=[red, red, red]) + self.superci(failed=failed))
        self.assertRegex(out, r"FAIL\s+failures \(superci\)\s+2 of 9 \(2 legs\)\s+<= 1 at a 1% false-rollback bound \(Blacksmith 0/11 runs = 0\.0%\)")
        self.assertIn("Blacksmith failure rate: 27.3% (3 of 11 runs) before, 0.0% (0 of 11 runs) after excluding 3 failed main jobs whose every failing test excused a superci failure", out)

    def test_scattered_blacksmith_flakes_on_other_tests_still_count_toward_the_allowance(self):
        """Main 6 of 20 failing on six different flaky tests, superci 3 of 10 on three others: the 1% bound at 30% over 10 runs is 7, so 3 pass."""
        main = [unit_log(f"suite > mainFlake{i}") for i in range(6)]
        sup = [unit_log(f"suite > superciFlake{i}") for i in range(3)]
        code, out = self.run_gate(self.baseline(red=main, n=14) + self.superci(n=7, failed=sup))
        self.assertRegex(out, r"PASS\s+failures \(superci\)\s+3 of 10 \(3 legs\)\s+<= 7 at a 1% false-rollback bound \(Blacksmith 6/20 runs = 30\.0%\)")
        self.assertIn("30.0% (6 of 20 runs) before, 30.0% (6 of 20 runs) after excluding 0 failed main jobs", out)

    def test_a_blacksmith_main_failure_that_cannot_be_read_still_counts_toward_the_rate(self):
        red = unit_log("suite > stampDoubles")
        code, out = self.run_gate(self.baseline(red=[red, None]) + self.superci(failed=[red]))
        self.assertIn("20.0% (2 of 10 runs) before, 10.0% (1 of 10 runs) after excluding 1 failed main job", out)
        self.assertIn("<= 3 at a 1% false-rollback bound (Blacksmith 1/10 runs = 10.0%)", out)

    def test_a_blacksmith_failure_off_main_or_with_no_test_named_still_counts_toward_the_rate(self):
        red = unit_log("suite > stampDoubles")
        feature = tj(6200, 0, "failure", "blacksmith", f"{self.job} (2)", red)
        feature["head_branch"] = "ci/feature"
        setup = tj(6300, 0, "failure", "blacksmith", f"{self.job} (2)", steps=[{"name": "Run tests", "conclusion": "success"}, {"name": "Install", "conclusion": "failure"}])
        code, out = self.run_gate(self.baseline(red=[red]) + [(6200, "ci/feature", "failure", [feature]), (6300, "main", "failure", [setup])] + self.superci(failed=[red]))
        self.assertIn("27.3% (3 of 11 runs) before, 18.2% (2 of 11 runs) after excluding 1 failed main job", out)

    def test_a_blacksmith_failure_with_a_hard_reason_or_a_second_test_outside_the_excused_ones_counts_toward_the_rate(self):
        red = unit_log("suite > stampDoubles")
        both = unit_log("suite > stampDoubles", "suite > other")
        stopped = unit_log("suite > stampDoubles", stopped="the 180 s a test file may run")
        code, out = self.run_gate(self.baseline(red=[red, both, stopped]) + self.superci(failed=[red]))
        self.assertIn("27.3% (3 of 11 runs) before, 18.2% (2 of 11 runs) after excluding 1 failed main job", out)

    def test_an_exclusion_resting_on_one_blacksmith_failure_is_tagged_and_one_resting_on_two_is_not(self):
        once, twice = unit_log("suite > once"), unit_log("suite > twice")
        base = self.baseline(red=[once + twice, twice])
        code, out = self.run_gate(base + self.superci(failed=[unit_log("suite > once", "suite > twice")]))
        self.assertIn("excluded (red on Blacksmith main too): src/a.test.ts :: suite > once (1 Blacksmith failure: flaky?), src/a.test.ts :: suite > twice in 9000", out)

    def test_an_exclusion_resting_on_two_blacksmith_failures_carries_no_tag(self):
        red = unit_log("suite > stampDoubles")
        code, out = self.run_gate(self.baseline(red=[red, red]) + self.superci(failed=[red]))
        self.assertIn("excluded (red on Blacksmith main too): src/a.test.ts :: suite > stampDoubles in 9000", out)
        self.assertNotIn("flaky?", out)

    def test_a_file_stopped_at_its_time_limit_counts_though_a_red_test_is_in_its_log(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, unit_log("suite > stampDoubles", stopped="the 180 s a test file may run"), "src/a.test.ts was stopped at the 180 s a test file may run", base_red=red)

    def test_a_file_terminated_by_a_signal_counts_though_a_red_test_is_in_its_log(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, red + STAMP + "test-files: src/a.test.ts terminated by SIGSEGV; stopping\n", "src/a.test.ts was terminated by SIGSEGV")

    def test_an_error_between_tests_counts_though_a_red_test_is_in_its_log(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, unit_log("suite > stampDoubles", unhandled=True, errors=1), "src/a.test.ts: an error between tests")

    def test_a_summary_counting_more_failures_than_the_log_names_counts(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, unit_log("suite > stampDoubles", reported=2), "src/a.test.ts: bun's summary counts 2 failures and errors, the log names 1 tests")

    def test_a_job_cut_by_its_timeout_counts_whether_the_conclusion_the_step_or_the_log_says_so(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, red, "the job timed out", conclusion="timed_out")
        self.beyond(red, red, "step 'Run tests' was cancelled: the job was cut short", steps=[{"name": "Run tests", "conclusion": "cancelled"}])
        self.beyond(red, red + STAMP + "##[error]The operation was canceled.\n", "the job was cut short (##[error]The operation was canceled.)")

    def test_a_failed_step_other_than_the_tests_counts_though_a_red_test_is_in_its_log(self):
        red = unit_log("suite > stampDoubles")
        steps = [{"name": "Run tests", "conclusion": "failure"}, {"name": "Record this shard's coverage", "conclusion": "failure"}]
        self.beyond(red, red, "step 'Record this shard's coverage' failed", steps=steps)

    def test_a_failure_named_only_by_its_file_counts_and_says_why(self):
        """Both fleets log the file with no test named: the names match, but a coarse name excuses nothing."""
        coarse = unit_log()
        code, out = self.run_gate(self.baseline(red=[coarse]) + self.superci(failed=[coarse]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, named by file or target only (fail closed): run 9000: named only by its file or target (src/a.test.ts)", out)
        self.assertNotIn("excluded (red on Blacksmith main too)", out)

    def test_a_blacksmith_run_started_by_hand_is_not_a_main_run_of_the_window(self):
        red = unit_log("suite > stampDoubles")
        by_hand = (6100, "main", "failure", [tj(6100, 0, "failure", "blacksmith", f"{self.job} (2)", red)], "workflow_dispatch")
        code, out = self.run_gate(self.baseline() + [by_hand] + self.superci(failed=[red]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, green on Blacksmith main: src/a.test.ts :: suite > stampDoubles in 9000", out)
        self.assertIn("0 main runs ended red", out)

    def test_a_log_that_is_not_valid_utf8_is_unreadable_and_counts_instead_of_stopping_the_check(self):
        LogGitHub.logs[9000] = None
        orig = LogGitHub.api

        def api(self, path, keep=True, raw=False):
            if path == "actions/jobs/9000/logs":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return orig(self, path, keep, raw)

        LogGitHub.api = api
        try:
            try:
                code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > stampDoubles")]))
            except UnicodeDecodeError as e:
                self.fail(f"the check stopped on an undecodable log: {e}")
        finally:
            LogGitHub.api = orig
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, failing tests unreadable (fail closed): run 9000: log not read (it is not valid UTF-8", out)

    def test_a_file_that_died_with_exit_1_and_no_bun_summary_counts_though_a_red_test_is_in_its_log(self):
        """bun 1.4.3: a second test calling process.exit(1) after a red one prints `(fail) red`, then nothing, and the runner logs `exited 1`."""
        red = unit_log("suite > stampDoubles")
        self.beyond(red, unit_log("suite > stampDoubles", summary=False), "src/a.test.ts exited 1 with no bun summary: the run died after its failures")

    def test_a_step_killed_with_exit_137_counts_though_a_red_test_is_in_its_log(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, red + STAMP + "##[error]Process completed with exit code 137.\n", "the step's process exited 137")

    def test_a_runner_that_lost_communication_with_the_server_counts(self):
        red = unit_log("suite > stampDoubles")
        self.beyond(red, red + STAMP + "##[error]The runner has lost communication with the server.\n", "the job was cut short (##[error]The runner has lost communication with the server.)")

    def test_a_step_with_no_conclusion_on_a_finished_job_counts(self):
        red = unit_log("suite > stampDoubles")
        steps = [{"name": "Run tests", "conclusion": "failure"}, {"name": "Upload unit test observations", "conclusion": None}]
        self.beyond(red, red, "step 'Upload unit test observations' has no conclusion on a finished job: the runner was lost", steps=steps)

    def test_an_unreadable_blacksmith_main_failure_names_its_hard_reason_not_an_empty_one(self):
        killed = STAMP + "##[error]Process completed with exit code 137.\n"
        code, out = self.run_gate(self.baseline(red=[killed]) + self.superci(failed=[unit_log("suite > stampDoubles")]))
        self.assertIn("1 of 1 failed jobs could not be read (the step's process exited 137); no exclusion is drawn from them", out)

    def test_a_cached_read_from_an_older_parser_is_not_served_and_the_job_is_read_again(self):
        """9152daa cached `hard=[]` for a job that died after a red test; the parser has since learned to mark it, so its entry must not be served."""
        red = unit_log("suite > stampDoubles")
        with tempfile.TemporaryDirectory() as cache:
            old = T.Cache(cache)
            old.get(f"tests:v2:{G.REPO}:9000", lambda: {"tests": ["src/a.test.ts :: suite > stampDoubles"], "coarse": [], "hard": [], "why": ""})
            code, out = self.run_gate(self.baseline(red=[red]) + self.superci(failed=[unit_log("suite > stampDoubles", summary=False)]), cache=cache)
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn(9000, LogGitHub.reads, "the job's log was read again")
        self.assertIn("exited 1 with no bun summary", out)

    def test_a_test_s_own_output_saying_the_runner_s_exit_text_does_not_make_a_red_on_main_failure_count(self):
        red = unit_log("suite > stampDoubles")
        code, out = self.run_gate(self.baseline(red=[red]) + self.superci(failed=[red + STAMP + "Process completed with exit code 137\n"]))
        self.assertRegex(out, r"failures \(superci\)\s+0 of 6")
        self.assertIn("excluded (red on Blacksmith main too)", out)

    def test_a_job_with_no_test_name_source_keeps_the_job_level_rule_and_says_so(self):
        self.job = "verify-tools"
        try:
            code, out = self.run_gate(self.baseline(red=[unit_log("suite > stampDoubles")]) + self.superci(failed=[unit_log("suite > stampDoubles")]))
        finally:
            self.job = "unit-tests"
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("no test-name source for verify-tools", out)
        self.assertEqual(LogGitHub.reads, [])


class IntegrationFailingTests(FailingHarness, unittest.TestCase):
    """The same rules for integration, whose log names failing targets as well as tests."""
    job = "integration"
    workflow = "integration-tests.yml"

    def test_a_target_red_on_main_is_excluded_and_a_new_one_counts(self):
        red = integration_log("src/integration/stampDoubles.integration.ts", "stamp > doubles")
        code, out = self.run_gate(self.baseline(red=[red]) + self.superci(failed=[red, integration_log("src/integration/other.integration.ts", "other > breaks")]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 7")
        self.assertIn("excluded (red on Blacksmith main too): src/integration/stampDoubles.integration.ts :: stamp > doubles (1 Blacksmith failure: flaky?) in 9000", out)
        self.assertIn("counted, green on Blacksmith main: src/integration/other.integration.ts :: other > breaks in 9001", out)

    def test_a_target_killed_by_its_watchdog_counts_even_when_main_has_it_too(self):
        red = integration_log("src/integration/stagedHistoryBare.integration.ts", watchdog=True)
        code, out = self.run_gate(self.baseline(red=[red]) + self.superci(failed=[red]))
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, failed beyond its named tests (fail closed): run 9000: src/integration/stagedHistoryBare.integration.ts hung past its watchdog and was killed", out)
        self.assertNotIn("excluded (red on Blacksmith main too)", out)

    def test_a_runner_crash_counts_though_a_red_target_is_in_its_log(self):
        red = integration_log("src/integration/stampDoubles.integration.ts", "stamp > doubles")
        crashed = integration_log("src/integration/stampDoubles.integration.ts", "stamp > doubles", crash="Gel went away")
        self.beyond(red, crashed, "the integration runner crashed: Gel went away")

    def test_a_target_that_exited_with_a_crash_code_counts_though_its_tests_are_red_on_main(self):
        red = integration_log("src/integration/stampDoubles.integration.ts", "stamp > doubles")
        self.beyond(red, integration_log("src/integration/stampDoubles.integration.ts", "stamp > doubles", exit_code=139),
                    "src/integration/stampDoubles.integration.ts exited 139, not bun's 1 for failed tests")

    def test_a_shard_cut_short_counts_though_a_red_target_is_in_its_log(self):
        red = integration_log("src/integration/stampDoubles.integration.ts", "stamp > doubles")
        cut = red + "\n".join(STAMP + l for l in ["[integration] 1 of 40 target(s) did not finish before SIGTERM:", " - src/integration/slow.integration.ts"]) + "\n"
        self.beyond(red, cut, "src/integration/slow.integration.ts did not finish: the shard was cut short")

    def test_a_target_that_died_with_exit_1_and_no_bun_summary_counts_though_a_red_test_is_in_its_log(self):
        t = "src/integration/stampDoubles.integration.ts"
        red = integration_log(t, "stamp > doubles")
        self.beyond(red, integration_log(t, "stamp > doubles", summary=False), f"{t} exited 1 with no bun summary: the run died after its failures")

    def test_a_census_leg_and_a_manual_run_are_not_main_s_ordinary_runs(self):
        a, b = integration_log("src/integration/a.integration.ts", "a > one"), integration_log("src/integration/b.integration.ts", "b > one")
        interim = (6100, "main", "failure", [tj(6100, 0, "failure", "blacksmith", "integration (2, interim)", a)], "schedule")
        census = (6101, "main", "failure", [tj(6101, 0, "failure", "blacksmith", "integration (2, v3)", b)], "schedule")
        runs = self.baseline() + [interim, census] + self.superci(failed=[a, b])
        code, out = self.run_gate(runs)
        self.assertRegex(out, r"failures \(superci\)\s+1 of 7")
        self.assertIn("excluded (red on Blacksmith main too): src/integration/a.integration.ts :: a > one (1 Blacksmith failure: flaky?) in 9000", out)
        self.assertIn("counted, green on Blacksmith main: src/integration/b.integration.ts :: b > one in 9001", out)
        self.assertIn("1 failed job read", out)

    def test_the_floor_is_reported_and_the_window_starts_after_it_here(self):
        code, out = self.run_gate(self.baseline() + self.superci())
        self.assertIn("window floor (integration): 4e75d94 at 2026-11-27T20:33:52Z", out)
        self.assertIn("nothing clamped", out)

    def test_a_window_that_starts_before_the_floor_is_clamped_and_says_so(self):
        now = T.ts("2026-11-28T00:00:00Z")
        floor = "2026-11-27T20:33:52Z"
        code, out = self.run_gate(self.baseline() + self.superci(), now=now, extra=["--since", "2026-11-27T12:00:00Z"])
        self.assertIn(f"--since 2026-11-27T12:00:00Z clamped to {floor}", out)
        self.assertIn(f"Blacksmith baseline start 2026-11-27T00:00:00Z clamped to {floor}", out)
        self.assertIn(f"blacksmith: created {floor} to 2026-11-28T00:00:00Z", out)
        self.assertIn(f"created {floor} to 2026-11-28T00:00:00Z", out.split("superci:")[1])

    def test_a_blacksmith_window_that_ends_before_the_floor_is_refused(self):
        with self.assertRaises(SystemExit) as e:
            self.run_gate(self.baseline() + self.superci(), extra=["--baseline-until", "2026-11-27T18:00:00Z", "--since", "2026-11-27T18:00:00Z"])
        self.assertIn("before window floor (integration)", str(e.exception))

    def test_unit_tests_parity_starts_at_ci_speeds_last_flake_fix(self):
        floor = "2026-11-28T05:52:41Z"
        since, b_lo, lines = G.clamp_window("unit-tests", T.ts("2026-11-28T03:00:00Z"), T.ts("2026-11-27T06:00:00Z"), T.ts("2026-11-28T08:00:00Z"))
        self.assertEqual((since, b_lo), (T.ts(floor), T.ts(floor)), "a unit-tests window before bdfa0fe counted Blacksmith runs that still had the flakes")
        self.assertIn(f"window floor (unit-tests): bdfa0fe at {floor}", lines[0])
        with self.assertRaises(SystemExit):
            G.clamp_window("unit-tests", T.ts("2026-11-28T03:00:00Z"), T.ts("2026-11-27T06:00:00Z"), T.ts("2026-11-28T05:00:00Z"))


class LogParsers(unittest.TestCase):
    def test_unit_names_are_file_and_test_with_the_timing_removed(self):
        p = G.parse_unit_log(unit_log("a > b", "c > d [with brackets]"))
        self.assertEqual((p.tests, p.coarse, p.hard), ({"src/a.test.ts :: a > b", "src/a.test.ts :: c > d [with brackets]"}, frozenset(), ()))

    def test_a_unit_file_that_failed_with_no_fail_line_is_coarse(self):
        p = G.parse_unit_log(unit_log(file="src/x.test.ts"))
        self.assertEqual((p.tests, p.coarse, p.hard), (frozenset(), {"src/x.test.ts"}, ()))

    def test_a_unit_file_stopped_at_its_limit_or_killed_is_hard_even_with_a_fail_line(self):
        p = G.parse_unit_log(unit_log("a > b", stopped="the 180 s a test file may run"))
        self.assertEqual(p.tests, {"src/a.test.ts :: a > b"})
        self.assertEqual(p.hard, ("src/a.test.ts was stopped at the 180 s a test file may run",))
        k = G.parse_unit_log(unit_log("a > b") + STAMP + "test-files: src/a.test.ts terminated by SIGSEGV; stopping\n")
        self.assertEqual(k.hard, ("src/a.test.ts was terminated by SIGSEGV",))

    def test_a_file_that_exited_with_a_code_other_than_bun_s_is_hard(self):
        self.assertEqual(G.parse_unit_log(unit_log("a > b", exit_code=137)).hard, ("src/a.test.ts exited 137, not bun's 1 for failed tests",))

    def test_an_error_between_tests_and_a_summary_counting_more_than_the_log_names_are_hard(self):
        self.assertEqual(G.parse_unit_log(unit_log("a > b", unhandled=True, errors=1)).hard,
                         ("src/a.test.ts: bun's summary counts 2 failures and errors, the log names 1 tests", "src/a.test.ts: an error between tests"))
        self.assertIn("counts 3 failures and errors, the log names 1 tests", G.parse_unit_log(unit_log("a > b", reported=3)).hard[0])

    def test_a_run_with_failures_a_non_zero_exit_and_no_ran_line_is_hard_and_one_that_ran_to_its_end_is_not(self):
        self.assertEqual(G.parse_unit_log(unit_log("a > b", summary=False)).hard, ("src/a.test.ts exited 1 with no bun summary: the run died after its failures",))
        self.assertEqual(G.parse_unit_log(unit_log("a > b")).hard, ())
        self.assertEqual(G.parse_integration_log(integration_log("t.ts", "s > one", summary=False)).hard, ("t.ts exited 1 with no bun summary: the run died after its failures",))
        self.assertEqual(G.parse_unit_log(unit_log("a > b", exit_line=False, summary=False)).hard, (), "no exit line: nothing says the run died")

    def test_a_step_process_exit_other_than_1_is_hard_and_1_is_not(self):
        self.assertEqual(G.parse_unit_log(STAMP + "##[error]Process completed with exit code 137.\n").hard, ("the step's process exited 137",))
        self.assertEqual(G.parse_integration_log(STAMP + "##[error]Process completed with exit code 143.\n").hard, ("the step's process exited 143",))
        self.assertEqual(G.parse_unit_log(STAMP + "##[error]Process completed with exit code 1.\n").hard, ())

    def test_a_file_that_runs_twice_is_judged_per_run_so_a_later_run_cannot_finish_an_earlier_one(self):
        passing = STAMP + "== bun test --isolate src/a.test.ts\n" + STAMP + " 1 pass\n" + STAMP + "Ran 1 test across 1 file. [5.00ms]\n"
        died = "src/a.test.ts exited 1 with no bun summary: the run died after its failures"
        self.assertEqual(G.parse_unit_log(unit_log("a > b", summary=False) + passing).hard, (died,), "a died run, then a finished one")
        self.assertEqual(G.parse_unit_log(unit_log("a > b") + unit_log("a > b", summary=False)).hard, (died,), "a finished red run, then a died one")
        self.assertEqual(G.parse_unit_log(unit_log("a > b") + passing).hard, (), "a finished red run and a passing one are not hard")

    def test_a_target_that_runs_twice_is_judged_per_run(self):
        t = "t.ts"
        passing = "\n".join(STAMP + l for l in ["[integration] ── target 1/2 (worker 1, 3.0s, exit 0): t.ts", " 1 pass", "Ran 1 test across 1 file. [5.00ms]", "[integration] ── end target 1/2"]) + "\n"
        died = "t.ts exited 1 with no bun summary: the run died after its failures"
        self.assertEqual(G.parse_integration_log(integration_log(t, "s > one", summary=False) + passing).hard, (died,), "a died target, then a finished one")
        self.assertEqual(G.parse_integration_log(integration_log(t, "s > one") + integration_log(t, "s > one", summary=False)).hard, (died,), "a finished red target, then a died one")
        self.assertEqual(G.parse_integration_log(integration_log(t, "s > one") + passing).hard, ())

    def test_the_text_of_the_runner_s_exit_line_inside_a_test_s_output_is_not_the_runner_s_line(self):
        self.assertEqual(G.parse_unit_log(unit_log("a > b") + STAMP + "Process completed with exit code 137\n").hard, ())
        self.assertEqual(G.parse_unit_log(unit_log("a > b") + STAMP + "  error: Process completed with exit code 137 was expected\n").hard, ())
        self.assertEqual(G.parse_unit_log(unit_log("a > b") + STAMP + "##[error]Process completed with exit code 137.\n").hard, ("the step's process exited 137",))
        self.assertEqual(G.parse_integration_log(integration_log("t.ts", "s > one") + STAMP + "Process completed with exit code 137\n").hard, ())

    def test_a_job_cut_by_its_timeout_is_hard(self):
        text = unit_log("a > b") + STAMP + "##[error]The operation was canceled.\n"
        self.assertEqual(G.parse_unit_log(text).hard, ("the job was cut short (##[error]The operation was canceled.)",))

    def test_a_clean_unit_log_and_ansi_colours_are_handled(self):
        self.assertEqual(G.parse_unit_log(STAMP + "== bun test --isolate f.ts\n" + STAMP + "\x1b[31m(fail)\x1b[0m x\n").tests, {"f.ts :: x"})
        self.assertEqual(G.parse_unit_log(STAMP + "test-files: all 3 files passed\n"), G.Parsed())

    def test_integration_targets_cut_short_are_coarse_and_hard(self):
        text = "\n".join(STAMP + l for l in ["[integration] 2 of 40 target(s) did not finish before SIGTERM:", " - src/integration/a.integration.ts", " - src/integration/b.integration.ts", "other line"]) + "\n"
        p = G.parse_integration_log(text)
        self.assertEqual((p.tests, p.coarse), (frozenset(), {"src/integration/a.integration.ts", "src/integration/b.integration.ts"}))
        self.assertEqual(len(p.hard), 2)

    def test_an_integration_target_with_fail_lines_is_named_by_its_tests_and_one_without_is_coarse(self):
        p = G.parse_integration_log(integration_log("t.ts", "s > one", "s > two"))
        self.assertEqual((p.tests, p.coarse, p.hard), ({"t.ts :: s > one", "t.ts :: s > two"}, frozenset(), ()))
        q = G.parse_integration_log(integration_log("t.ts"))
        self.assertEqual((q.tests, q.coarse, q.hard), (frozenset(), {"t.ts"}, ()))

    def test_an_integration_runner_crash_a_watchdog_kill_and_an_odd_exit_code_are_hard(self):
        self.assertEqual(G.parse_integration_log(integration_log("t.ts", "s > one", crash="boom")).hard, ("the integration runner crashed: boom",))
        self.assertEqual(G.parse_integration_log(integration_log("t.ts", "s > one", watchdog=True)).hard, ("t.ts hung past its watchdog and was killed",))
        self.assertEqual(G.parse_integration_log(integration_log("t.ts", "s > one", exit_code=139)).hard, ("t.ts exited 139, not bun's 1 for failed tests",))



# ---------------------------------------------------------------------------------------------------------------------
# A split key (`unit-tests@50`): one window of runs, partitioned by the fleet each run's legs ran on, and no earlier baseline.
# ---------------------------------------------------------------------------------------------------------------------

class SplitGitHub(LogGitHub):
    """LogGitHub that remembers every run whose jobs were read."""
    read = []

    def run_jobs(self, run_id, attempts="latest", fresh=False):
        SplitGitHub.read.append(run_id)
        return super().run_jobs(run_id, attempts, fresh)


class SplitWindow(unittest.TestCase):
    """cmd_job with --split over a canned GitHub (and the listener's records for the events source). A run is `[fleet per leg]`: the legs of a run
    are one job's matrix. A run created before --since is in the fake listing anyway, as a listing that ignored its window would leave it."""
    job, workflow = "unit-tests", "lint-test-backend.yml"

    def setUp(self):
        LogGitHub.logs, LogGitHub.reads, SplitGitHub.read = {}, [], []
        self.windows = []

    def leg(self, jid, run, conclusion, fleet, log=None, when=3000, branch="pr"):
        at = NOW - when
        j = gh_job(jid, run, 1, conclusion, at, at + 2, at + 90, fleet=fleet, name=f"{self.job} (1)", sha=f"sha{jid}", branch=branch)
        j["steps"] = []
        if log is not None:
            LogGitHub.logs[jid] = log
        return j

    def run_of(self, rid, fleets, red=(), when=3000, branch="pr", logs=None):
        """(run id, branch, run conclusion, jobs): one leg a fleet; the legs whose index is in `red` fail, with the log `logs` gives them."""
        jobs = [self.leg(rid * 10 + i, rid, "failure" if i in red else "success", f, (logs or {}).get(i), when, branch) for i, f in enumerate(fleets)]
        return (rid, branch, "failure" if red else "success", jobs)

    def runs(self, fleet_name, n, first, red=(), legs=1):
        """n runs on one fleet, ids first.., whose indexes in `red` fail (their first leg)."""
        return [self.run_of(first + i, [fleet_name] * legs, red={0} if i in red else ()) for i in range(n)]

    def run_gate(self, runs, extra=(), now=NOW, split="50", records=None, canary=True):
        """(code, output); a refusal (argparse's or the gate's own) is returned as output, not raised."""
        LogGitHub.jobs, LogGitHub.extra_calls = {}, []
        listing = []
        for rid, branch, conclusion, jobs in runs:
            LogGitHub.jobs[rid] = jobs
            listing.append({"id": rid, "created_at": jobs[0]["created_at"], "head_branch": branch, "conclusion": conclusion, "event": "push"})
        saved = (G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events, G.time.time, G.alarm_states)
        G.T.GitHub, G.time.time = SplitGitHub, lambda: now
        G.runs_of = lambda gh, wf, lo, hi: (self.windows.append((lo, hi)), listing)[1]
        G.T.gather = lambda *a, **k: {}
        G.T.build = lambda j, ev: type("TL", (), {"wall": 1.0, "unexplained": 0.5})()
        G.T.listener_events = lambda profile, lo, hi, where=None: records or []
        G.alarm_states = lambda *a, **k: {}
        out, err = io.StringIO(), io.StringIO()
        try:
            with tempfile.TemporaryDirectory() as d:
                limits = os.path.join(d, "limits.tsv")
                with open(limits, "w") as fh:
                    fh.write(f"{self.workflow}\t{self.job}\t200\tx\n")
                since = [] if "--since" in extra else ["--since", T.iso(now - 7200)]
                argv = ["--cache", d, "job", self.job, "--workflow", self.workflow, "--branch-glob", "*", "--limits", limits,
                        "--superci-source", "events" if records is not None else "github", *since, *(["--split", split] if split else []),
                        *(["--canary"] if canary else []), *extra]
                try:
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        a = G.build_parser().parse_args(argv)
                        code = a.fn(a)
                except SystemExit as e:
                    code = e.code
                    out.write(err.getvalue() + (e.code if isinstance(e.code, str) else ""))
                return code, out.getvalue()
        finally:
            G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events, G.time.time, G.alarm_states = saved

    def line(self, out, start):
        return next((l for l in out.splitlines() if l.startswith(start)), "")

    def test_both_halves_are_read_from_one_window_by_the_fleet_each_run_ran_on(self):
        old = self.run_of(650, ["blacksmith"], red={0}, when=9000)  # before --since: a baseline run, which a split has none of
        mixed = self.run_of(700, ["superci", "blacksmith"], red={0, 1})
        code, out = self.run_gate(self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200) + [mixed, old])
        self.assertEqual(self.windows, [(NOW - 7200, NOW)], "one listing, of the one window")
        self.assertNotIn(650, SplitGitHub.read, "a Blacksmith run before --since is not read")
        self.assertIn(700, SplitGitHub.read)
        self.assertRegex(out, r"n \(superci runs\)\s+6\b")
        self.assertRegex(out, r"failures \(superci\)\s+0 of 6 \(0 legs\)")
        self.assertIn("Blacksmith 0/6 runs = 0.0%", out, "neither the old run nor the mixed run's Blacksmith leg is in the Blacksmith half")
        self.assertIn("no earlier baseline", out)

    def test_a_run_with_legs_on_both_fleets_is_a_routing_fault_row_and_in_neither_half(self):
        mixed = self.run_of(700, ["superci", "blacksmith"], red={0, 1})
        code, out = self.run_gate(self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200) + [mixed])
        self.assertRegex(out, r"FAIL\s+routing faults \(runs on both fleets\)\s+1 of 13 runs")
        self.assertIn("700", self.line(out.replace("  FAIL  ", "").replace("  PASS  ", ""), "routing faults"))
        self.assertRegex(out, r"n \(superci runs\)\s+6\b", "the mixed run's superci leg is not a superci run")
        self.assertRegex(out, r"split ratio.*6 of 12 runs = 50\.0%", "nor in the ratio's count")

    def test_until_ends_the_one_window_of_a_split_and_a_run_after_it_is_in_neither_half(self):
        late = self.run_of(900, ["blacksmith"], red={0}, when=600)  # created 10 min before NOW, after --until
        code, out = self.run_gate(self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200) + [late], canary=False,
                                  extra=["--until", T.iso(NOW - 1200)])
        self.assertEqual(self.windows, [(NOW - 7200, NOW - 1200)], "one listing, of the window up to --until")
        self.assertNotIn(900, SplitGitHub.read, "a run created after --until is not read")
        self.assertIn("Blacksmith 0/6 runs = 0.0%", out, "nor in the Blacksmith half")
        self.assertIn(f"to {T.iso(NOW - 1200)}", out)

    def test_until_is_refused_with_canary_and_when_it_is_not_past(self):
        code, out = self.run_gate(self.runs("superci", 6, 100), extra=["--until", T.iso(NOW - 1200)])
        self.assertIn("refusing: --until with --canary", out)
        code, out = self.run_gate(self.runs("superci", 6, 100), canary=False, extra=["--until", T.iso(NOW + 60)])
        self.assertIn("is not a past UTC time", out)
        code, out = self.run_gate(self.runs("superci", 6, 100), canary=False, extra=["--until", "yesterday"])
        self.assertIn("is not a past UTC time", out)

    def test_a_clean_split_has_a_passing_routing_row(self):
        code, out = self.run_gate(self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200))
        self.assertRegex(out, r"PASS\s+routing faults \(runs on both fleets\)\s+0 of 12 runs")

    def test_a_rerun_attempt_on_the_other_fleet_is_a_routing_fault_too(self):
        first = self.leg(7001, 701, "failure", "superci")
        second = gh_job(7002, 701, 2, "success", NOW - 3000, NOW - 2900, NOW - 2800, fleet="blacksmith", name=f"{self.job} (1)", sha="sha7001", branch="pr")
        second["steps"] = []
        rerun = (701, "pr", "success", [first, second])
        code, out = self.run_gate(self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200) + [rerun])
        self.assertRegex(out, r"FAIL\s+routing faults \(runs on both fleets\)\s+1 of 13 runs")

    def test_a_routing_fault_is_report_only_the_canary_keeps_and_its_line_says_so(self):
        mixed = self.run_of(700, ["superci", "blacksmith"], red={0, 1})
        code, out = self.run_gate(self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200) + [mixed])
        self.assertEqual(code, G.KEEP, out)
        line = self.line(out, "canary ")
        self.assertTrue(line.startswith("canary unit-tests@50: KEEP"), line)
        self.assertIn("routing fault", line, "loud: the line canary.sh logs says a run was on both fleets")
        self.assertIn("no rollback", line)
        rows = [G.Row(n, "x", "y", G.FAIL) for n in G.SPLIT_ROWS]
        self.assertEqual(G.canary_verdict(rows, {}), [], "a FAIL of the split rows never reaches a verdict")
        self.assertFalse(set(G.SPLIT_ROWS) & set(G.ROLLBACK_ROWS))

    def test_the_ratio_row_passes_on_a_fifty_fifty_window_and_fails_on_a_ninety_ten_one_labelled_at_fifty(self):
        code, out = self.run_gate(self.runs("superci", 10, 100) + self.runs("blacksmith", 10, 200))
        self.assertRegex(out, r"PASS\s+split ratio \(superci share of runs\)\s+10 of 20 runs = 50\.0%")
        code, out = self.run_gate(self.runs("superci", 18, 100) + self.runs("blacksmith", 2, 200))
        self.assertRegex(out, r"FAIL\s+split ratio \(superci share of runs\)\s+18 of 20 runs = 90\.0%")
        self.assertIn("50%", next(l for l in out.splitlines() if "split ratio" in l), "the row names the percent it was held to")
        self.assertEqual(code, G.KEEP, "report-only: a skewed split is megpt-mono's routing, and no superci job was harmed")
        self.assertIn("ratio", self.line(out, "canary "), "but the canary line says so")

    def test_the_same_ninety_ten_window_is_the_split_it_is_labelled_when_the_key_says_ninety(self):
        code, out = self.run_gate(self.runs("superci", 18, 100) + self.runs("blacksmith", 2, 200), split="90")
        self.assertRegex(out, r"PASS\s+split ratio.*18 of 20 runs = 90\.0%")
        self.assertTrue(self.line(out, "canary ").startswith("canary unit-tests@90:"))

    def test_the_ratio_is_an_exact_two_sided_binomial_test_at_the_false_rollback_rate(self):
        self.assertTrue(hasattr(G, "binomial_two_sided_p"))
        self.assertAlmostEqual(G.binomial_two_sided_p(10, 20, 0.5), 1.0)
        self.assertAlmostEqual(G.binomial_two_sided_p(18, 20, 0.5), 2 * (1 + 20 + 190) / 2 ** 20, places=12)
        self.assertAlmostEqual(G.binomial_two_sided_p(2, 20, 0.1), 1.0, msg="the likeliest outcome of 20 at 10% is 2")
        p15, p16, p17 = (G.binomial_two_sided_p(k, 20, 0.5) for k in (15, 16, 17))
        self.assertTrue(p15 > G.FALSE_ROLLBACK_RATE and p16 > G.FALSE_ROLLBACK_RATE and p17 < G.FALSE_ROLLBACK_RATE, (p15, p16, p17))
        self.assertAlmostEqual(G.binomial_two_sided_p(5000, 10000, 0.5), 1.0, msg="no overflow at a long canary's n")
        self.assertEqual(G.binomial_two_sided_p(0, 0, 0.5), 1.0)

    def test_nothing_in_either_half_is_inconclusive_not_a_pass(self):
        self.assertTrue(hasattr(G, "split_rows"))
        rows = rows_by_name(G.split_rows(50, {}))
        self.assertEqual((rows[G.ROUTING_ROW].status, rows[G.RATIO_ROW].status), (G.PASS, G.NOISE))

    # Nov 28 07:36Z: unit-tests rolled back on 6 broken PRs, counted against superci's runs of the hour and Blacksmith's of the 24 h before, which
    # had another mix of PRs. Both halves of one window see the same PRs.
    def broken(self, fleet_name, ids, first):
        return [self.run_of(first + i, [fleet_name, fleet_name], red={0} if i in ids else ()) for i in range(15)]

    def test_six_broken_prs_spread_over_both_halves_equally_keep(self):
        code, out = self.run_gate(self.broken("superci", {0, 1, 2}, 100) + self.broken("blacksmith", {0, 1, 2}, 200))
        self.assertRegex(out, r"failures \(superci\)\s+3 of 15 \(3 legs\)")
        self.assertIn("Blacksmith 3/15 runs = 20.0%", out)
        self.assertEqual(code, G.KEEP, out)
        self.assertTrue(self.line(out, "canary ").startswith("canary unit-tests@50: KEEP"))

    def test_a_fault_in_one_leg_of_every_superci_run_rolls_back_by_ten_runs(self):
        blacksmith = self.broken("blacksmith", {0, 1, 2}, 200)
        verdict = lambda n: self.run_gate([self.run_of(100 + i, ["superci", "superci"], red={0}) for i in range(n)] + blacksmith)
        code, out = verdict(10)
        self.assertEqual(code, G.ROLLBACK, out)
        self.assertRegex(out, r"FAIL\s+failures \(superci\)\s+10 of 10 \(10 legs\)")
        self.assertIn("ROLL BACK (failures (superci): 10 of 10 (10 legs) vs Fisher's exact p 8.75e-05 > 0.01 that superci's half fails more than Blacksmith's (Blacksmith 3/15 runs = 20.0%)", out)
        self.assertTrue(self.line(out, "canary ").startswith("canary unit-tests@50: ROLL BACK"))
        first = next(n for n in range(1, 11) if verdict(n)[0] == G.ROLLBACK)
        self.assertLessEqual(first, 10)

    # Review of #90: a split's Blacksmith half is small early in a watch, and its rate is no exact rate. Fisher's exact test weighs both halves'
    # sizes, and a half of under MIN_RUNS runs compares nothing: the floor.
    def test_a_blacksmith_half_of_four_runs_is_no_rate_and_a_superci_harm_rolls_back(self):
        superci = self.runs("superci", 34, 100, red=set(range(14)))
        code, out = self.run_gate(superci + self.runs("blacksmith", 4, 900, red={0}), split="90")
        self.assertEqual(code, G.ROLLBACK, out)
        self.assertIn("the split's Blacksmith half has 4 runs, under 5, so the floor", out)

    def test_pr_noise_on_superci_s_half_against_a_clean_blacksmith_half_is_chance_and_keeps(self):
        code, out = self.run_gate(self.runs("superci", 7, 100, red={0, 1, 2}) + self.runs("blacksmith", 7, 200))
        self.assertEqual(code, G.KEEP, out)
        self.assertIn("Fisher's exact p 0.0962 > 0.01", out)

    def test_a_p90_against_a_blacksmith_half_of_three_runs_is_noise_and_sends_nothing_back(self):
        rows = {r.name: r for r in G.evaluate_job([obs(300.0 if i < 5 else 80.0, 2.0, fleet="superci", run=100 + i) for i in range(25)],
                                                    [obs(80.0, 2.0, fleet="blacksmith", run=900 + i) for i in range(3)], 400.0, [0.5] * 10, split=True)}
        self.assertEqual(rows[G.SHARD_ROW].status, G.NOISE, "these legs are named for no shard, so none is paired")
        for name in ("queue wait p50", "queue wait p90"):
            self.assertEqual(rows[name].status, G.NOISE, name)
            self.assertTrue(rows[name].note.startswith("no Blacksmith runs"), rows[name].note)
        self.assertNotIn("wall", " ".join(G.canary_verdict(list(rows.values()), {n: "OK" for n in G.ROLLBACK_ALARMS})))

    # The failures row excuses a superci failure on a test red on Blacksmith's main. In a split the red set is read from the same window's
    # Blacksmith half: the main runs of the window that ran on Blacksmith, not a routing fault's Blacksmith leg and not a run before --since.
    def red_main(self, rid, fleets, **kw):
        red = {i for i, f in enumerate(fleets) if f == "blacksmith"}
        return self.run_of(rid, fleets, red=red, branch="main", logs={i: unit_log("suite > stampDoubles") for i in red}, **kw)

    def superci_red(self):
        return [self.run_of(9000, ["superci"], red={0}, logs={0: unit_log("suite > stampDoubles")})] + self.runs("superci", 5, 100)

    def test_a_superci_failure_on_a_test_red_on_the_same_windows_blacksmith_main_is_excluded(self):
        code, out = self.run_gate(self.superci_red() + self.runs("blacksmith", 6, 200) + [self.red_main(800, ["blacksmith"])])
        self.assertRegex(out, r"failures \(superci\)\s+0 of 6")
        self.assertIn("excluded (red on Blacksmith main too): src/a.test.ts :: suite > stampDoubles", out)
        self.assertIn("red on Blacksmith main in runs 800", out)

    def test_a_main_run_with_legs_on_both_fleets_is_not_blacksmith_main_s_red(self):
        code, out = self.run_gate(self.superci_red() + self.runs("blacksmith", 6, 200) + [self.red_main(800, ["superci", "blacksmith"])])
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertIn("counted, green on Blacksmith main: src/a.test.ts :: suite > stampDoubles in 9000", out)
        self.assertNotIn(8001, LogGitHub.reads, "the mixed run's Blacksmith log was not read as main's red")

    def test_a_red_main_run_before_since_is_not_in_the_window_and_excuses_nothing(self):
        code, out = self.run_gate(self.superci_red() + self.runs("blacksmith", 6, 200) + [self.red_main(800, ["blacksmith"], when=9000)])
        self.assertRegex(out, r"failures \(superci\)\s+1 of 6")
        self.assertNotIn(800, SplitGitHub.read)

    def test_a_main_run_that_ran_on_superci_is_not_blacksmith_main_either(self):
        main_on_superci = self.run_of(800, ["superci"], red={0}, branch="main", logs={0: unit_log("suite > stampDoubles")})
        code, out = self.run_gate(self.superci_red() + self.runs("blacksmith", 6, 200) + [main_on_superci])
        self.assertRegex(out, r"failures \(superci\)\s+2 of 7")
        self.assertNotIn("excluded (red on Blacksmith main too)", out)

    def test_a_split_asks_for_one_window_and_refuses_what_would_make_a_second(self):
        for extra, why in ((["--baseline-until", "2026-12-01T10:00:00Z"], "--baseline-until"), (["--max-runs", "20"], "--max-runs")):
            code, out = self.run_gate(self.runs("superci", 5, 100) + self.runs("blacksmith", 5, 200), extra=extra)
            self.assertIn(f"refusing: {why}", out)
            self.assertNotEqual(code, 0)
        code, out = self.run_gate(self.runs("superci", 5, 100), split="33")
        self.assertIn("10, 50 or 90", out)
        self.assertNotEqual(code, 0)

    def test_the_window_floor_clamps_since_alone_and_says_so(self):
        floor, now = "2026-11-28T05:52:41Z", T.ts("2026-11-28T08:00:00Z")
        runs = self.runs("superci", 5, 100) + self.runs("blacksmith", 5, 200)
        before = self.run_of(650, ["blacksmith"], red={0})  # created 05:00Z, before the floor
        for r, at in [(r, now - 3000) for r in runs] + [(before, now - 10_800)]:
            for j in r[3]:
                j.update(created_at=T.iso(at), started_at=T.iso(at + 2), completed_at=T.iso(at + 90))
        code, out = self.run_gate(runs + [before], now=now, extra=["--since", "2026-11-28T03:00:00Z"])
        self.assertIn(f"--since 2026-11-28T03:00:00Z clamped to {floor}", out)
        self.assertNotIn("Blacksmith baseline start", out, "a split has no baseline to clamp")
        self.assertEqual(self.windows, [(T.ts(floor), now)])
        self.assertNotIn(650, SplitGitHub.read, "a run from before the floor is no parity sample")

    def test_clamp_window_for_a_split_reports_only_since(self):
        since, b_lo, lines = G.clamp_window("unit-tests", T.ts("2026-11-28T03:00:00Z"), T.ts("2026-11-28T03:00:00Z"), T.ts("2026-11-28T08:00:00Z"), split=True)
        self.assertEqual((since, b_lo), (T.ts("2026-11-28T05:52:41Z"),) * 2)
        self.assertEqual(len(lines), 1)
        self.assertIn("--since 2026-11-28T03:00:00Z clamped to 2026-11-28T05:52:41Z", lines[0])
        self.assertNotIn("Blacksmith baseline", lines[0])

    def test_superci_records_are_the_superci_half_and_a_record_of_a_run_outside_the_window_is_left_out(self):
        recs = [record(f"g{i}", 2, 88, run=100 + i, name="unit-tests (1)", queued_at=NOW - 3000) for i in range(6)]
        recs += [record("m1", 2, 88, run=700, name="unit-tests (1)", queued_at=NOW - 3000), record("old", 2, 88, run=999, name="unit-tests (1)", queued_at=NOW - 3000)]
        supercis = [self.run_of(100 + i, ["superci"]) for i in range(6)]
        mixed = self.run_of(700, ["blacksmith"])  # the record says superci took a leg of run 700, GitHub that Blacksmith took another
        code, out = self.run_gate(supercis + self.runs("blacksmith", 6, 200) + [mixed], records=[dict(r, t=NOW) for r in recs])
        self.assertRegex(out, r"n \(superci runs\)\s+6\b", "run 999 is not in the window's listing, and run 700 is a routing fault")
        self.assertRegex(out, r"FAIL\s+routing faults \(runs on both fleets\)\s+1 of 13 runs")
        self.assertRegex(out, r"split ratio.*6 of 12 runs")
        self.assertIn("listener's job records", out)
        self.assertEqual(self.windows, [(NOW - 7200, NOW)])

    def test_without_split_nothing_changes(self):
        code, out = self.run_gate(self.runs("superci", 5, 100) + self.runs("blacksmith", 5, 200), split=None, canary=False)
        self.assertNotIn("routing faults", out)
        self.assertNotIn("split ratio", out)
        self.assertIn("baseline", out)


class LikeForLike(unittest.TestCase):
    """A key's two halves are compared on the same kind of runs: the merge-queue runs (`trunk-merge/*`) of the window are left out of both halves, in every row,
    so a window that still holds a few superci ran before megpt-mono sent the queue to Blacksmith is judged on PR and main runs alone too. A run's branch is the
    listing's head_branch (no extra read), joined to each leg by run id."""
    job, workflow = SplitWindow.job, SplitWindow.workflow
    run_gate, line = SplitWindow.run_gate, SplitWindow.line
    QUEUE = "trunk-merge/pr-1"

    def setUp(self):
        LogGitHub.logs, LogGitHub.reads, SplitGitHub.read = {}, [], []
        self.windows = []

    def timed(self, rid, fleet, wall, branch="pr", queue=2.0, i=0):
        """(run, branch, conclusion, jobs): one leg of `wall` seconds, a second apart in its start from the run before it."""
        at = NOW - 6000 + 30 * (rid % 100) + i
        j = gh_job(rid * 10, rid, 1, "success", at, at + queue, at + queue + wall, fleet=fleet, name=f"{self.job} (1)", sha=f"sha{rid}", branch=branch)
        j["steps"] = []
        return (rid, branch, "success", [j])

    def wall(self, base, i):
        return base * (1 + 0.02 * ((i * 7) % 11 - 5) / 5)

    def runs(self, fleet, n, first, base, branch="pr"):
        return [self.timed(first + i, fleet, self.wall(base, i), branch) for i in range(n)]

    def without_the_rule(self, runs, **kw):
        """run_gate as the gate was before the rule: every Blacksmith run in its half."""
        had = G.__dict__.get("like_for_like")
        G.like_for_like = lambda S_jobs, B_jobs, listed: (S_jobs, B_jobs, (set(), set()))
        try:
            return self.run_gate(runs, **kw)
        finally:
            if had is None:
                del G.like_for_like
            else:
                G.like_for_like = had

    def padded(self, queue_on_superci=False):
        """superci 20% slower than Blacksmith's PR runs (a rollback on its own), against Blacksmith's PR runs padded with as many queue runs 3x as slow."""
        runs = self.runs("superci", 30, 100, 72) + self.runs("blacksmith", 30, 200, 60)
        runs += self.runs("blacksmith", 30, 300, 180, branch=self.QUEUE)
        if queue_on_superci:
            runs += self.runs("superci", 30, 400, 216, branch=self.QUEUE)
        return runs

    def test_blacksmiths_slower_queue_runs_no_longer_flatter_a_superci_without_any(self):
        code, out = self.without_the_rule(self.padded())
        self.assertEqual(code, G.KEEP, "the pad (a median of 118 s against superci's 72 s) hides a superci 20% slower than Blacksmith's PR runs")
        self.assertRegex(out, r"queue \+ wall \(per shard\)\s+geometric mean 0\.\d+x")
        code, out = self.run_gate(self.padded())
        self.assertEqual(code, G.ROLLBACK, out)
        self.assertIn("ROLL BACK", self.line(out, "canary "))
        self.assertRegex(out, r"queue \+ wall \(per shard\)\s+geometric mean 1\.19\d*x")
        self.assertIn("queue runs left out: superci 0, Blacksmith 30 (trunk-merge/*: like with like", out)
        self.assertRegex(out, r"n \(superci runs\)\s+30\b")
        self.assertRegex(out, r"blacksmith  wall  n=30 ")
        self.assertRegex(out, r"split ratio.*30 of 90 runs", "the routing rows still see every run: a queue run on both fleets would be a fault")

    def test_the_verdict_after_the_rule_is_the_one_of_a_window_that_never_had_the_pad(self):
        clean = self.runs("superci", 30, 100, 72) + self.runs("blacksmith", 30, 200, 60)
        code, out = self.run_gate(self.padded())
        code_clean, out_clean = self.run_gate(clean)
        self.assertEqual(code, code_clean)
        self.assertNotIn("queue runs left out", out_clean)
        rows = lambda o: [l for l in o.splitlines() if re.match(r"\s+(PASS|FAIL|NOISE)\s", l) and "routing faults" not in l and "split ratio" not in l]
        self.assertEqual(rows(out), rows(out_clean), "every row but the routing ones: the same")

    def test_queue_runs_on_both_halves_are_left_out_of_both(self):
        runs = self.padded(queue_on_superci=True)
        code, out = self.run_gate(runs)
        self.assertIn("queue runs left out: superci 30, Blacksmith 30 (trunk-merge/*", out)
        self.assertRegex(out, r"n \(superci runs\)\s+30\b", "the 30 queue runs of superci are out of its half too")
        self.assertEqual(code, G.ROLLBACK, "judged on PR runs alone: superci 72 s against Blacksmith's 60 s")
        self.assertEqual(code, self.run_gate(self.runs("superci", 30, 100, 72) + self.runs("blacksmith", 30, 200, 60))[0])

    def test_a_transition_window_with_a_few_old_superci_queue_runs_leaves_all_of_them_out(self):
        runs = self.runs("superci", 30, 100, 72) + self.runs("blacksmith", 30, 200, 60) + self.runs("blacksmith", 30, 300, 180, branch=self.QUEUE)
        runs += self.runs("superci", 2, 400, 216, branch=self.QUEUE)
        code, out = self.run_gate(runs)
        self.assertIn("queue runs left out: superci 2, Blacksmith 30 (trunk-merge/*", out)
        self.assertRegex(out, r"n \(superci runs\)\s+30\b")
        self.assertEqual(code, G.ROLLBACK, out)
        self.assertEqual(self.without_the_rule(runs)[0], G.KEEP, "before: the two old queue runs switched the rule off while Blacksmith's half filled with queue copies")

    def test_no_queue_run_anywhere_is_unchanged(self):
        runs = self.runs("superci", 30, 100, 60) + self.runs("blacksmith", 30, 200, 60)
        code, out = self.run_gate(runs)
        self.assertNotIn("queue runs left out", out)
        self.assertEqual(code, G.KEEP, out)
        self.assertEqual((code, out), self.without_the_rule(runs))

    def test_a_branch_that_only_mentions_the_queue_prefix_is_not_a_queue_run(self):
        runs = self.runs("superci", 30, 100, 60, branch="feature/trunk-merge/x") + self.runs("blacksmith", 30, 200, 60)
        code, out = self.run_gate(runs)
        self.assertNotIn("queue runs left out", out)
        self.assertEqual((code, out), self.without_the_rule(runs))

    def test_the_prefix_is_matched_in_any_case_as_githubs_startswith_is(self):
        runs = self.runs("superci", 30, 100, 72) + self.runs("blacksmith", 30, 200, 60) + self.runs("blacksmith", 5, 300, 180, branch="Trunk-Merge/pr-1")
        self.assertIn("queue runs left out: superci 0, Blacksmith 5", self.run_gate(runs)[1])

    def test_it_costs_no_github_read_beyond_the_ones_the_split_makes(self):
        self.run_gate(self.padded())
        read, extra = list(SplitGitHub.read), list(LogGitHub.extra_calls)
        SplitGitHub.read = []
        self.without_the_rule(self.padded())
        self.assertEqual(sorted(read), sorted(SplitGitHub.read), "the same runs' jobs are read as before the rule: a queue run's too, for the routing rows")
        self.assertEqual(sorted(read), sorted(set(read)), "once each")
        self.assertEqual(extra, [], "and no other GitHub call is made for the branch")

    def test_the_rule_reads_superci_s_records_too_by_the_run_each_names(self):
        # the record of a pull request's job names its merge ref, not the head branch: the run id is what joins it to the listing's branch
        recs = [dict(record(f"g{i}", 2, self.wall(72, i), run=100 + i, name=f"{self.job} (1)", queued_at=NOW - 6000 + 30 * i, branch="pull/9/merge"), t=NOW) for i in range(30)]
        runs = self.runs("superci", 30, 100, 72) + self.runs("blacksmith", 30, 200, 60) + self.runs("blacksmith", 30, 300, 180, branch=self.QUEUE)
        code, out = self.run_gate(runs, records=recs)
        self.assertIn("queue runs left out: superci 0, Blacksmith 30", out)
        self.assertIn("listener's job records", out)
        recs += [dict(record(f"q{i}", 2, self.wall(180, i), run=400 + i, name=f"{self.job} (1)", queued_at=NOW - 6000 + 30 * i, branch="pull/9/merge"), t=NOW) for i in range(30)]
        code, out = self.run_gate(runs + self.runs("superci", 30, 400, 180, branch=self.QUEUE), records=recs)
        self.assertIn("queue runs left out: superci 30, Blacksmith 30", out, "a record of a queue run on superci's half is left out too, by its run")

    def test_the_rule_is_pure_over_the_two_halves_and_the_listing(self):
        self.assertTrue(hasattr(G, "like_for_like"))
        listed = [{"id": 1, "head_branch": "main"}, {"id": 2, "head_branch": "trunk-merge/a"}, {"id": 3, "head_branch": None}, {"id": 4, "head_branch": "Trunk-Merge/b"}]
        j = lambda run: {"run_id": run}
        self.assertEqual(G.like_for_like([j(1)], [j(1), j(2), j(2), j(3), j(9)], listed), ([j(1)], [j(1), j(3), j(9)], (set(), {2})), "a run the listing lacks (9) or gives no branch (3) is not a queue run")
        self.assertEqual(G.like_for_like([j(1), j(2), j(4)], [j(1), j(2)], listed), ([j(1)], [j(1)], ({2, 4}, {2})), "a queue run on both halves leaves both, in any case")
        self.assertEqual(G.like_for_like([], [j(1), j(2)], listed), ([], [j(1)], (set(), {2})))
        S, B = [j(1)], [j(1)]
        self.assertEqual(G.like_for_like(S, B, [{"id": 1, "head_branch": "main"}]), (S, B, (set(), set())), "no queue run in the window: unchanged")


class SplitCanary(CanaryTree):
    """canary.sh over a split key: the gate is called with the key and --split, SUPERCI_JOBS is matched by key, and `set` takes only a real split."""

    def setUp(self):
        super().setUp()
        self.stateful_jobs()
        self.trace = os.path.join(self.tmp, "gate-args")
        self.env["TRACE"] = self.trace

    GATE = "import os, sys\nopen(os.environ['TRACE'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\nprint('canary stub: KEEP')\nraise SystemExit(0)\n"
    ROLL = "import os, sys\nopen(os.environ['TRACE'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\nprint('canary stub: ROLL BACK')\nraise SystemExit(3)\n"

    def listing(self, value):
        with open(self.env["JOBS_FILE"], "w") as fh:
            fh.write(value)

    def gate_args(self):
        if not os.path.exists(self.trace):
            return []
        with open(self.trace) as fh:
            return [line.split() for line in fh.read().splitlines()]

    def left(self):
        with open(self.env["JOBS_FILE"]) as fh:
            return json.load(fh)

    def helper(self, value, **extra):
        env = dict(self.env, SUPERCI_APP_TOKEN_CMD=TOKEN_SCOPED, **extra)
        return subprocess.run(["bash", os.path.join(HERE, "canary.sh"), "set", value], env=env, capture_output=True, text=True, timeout=60)

    def test_a_split_job_calls_the_gate_with_its_key_and_split_and_no_baseline_until(self):
        self.listing('["test-go","unit-tests@50"]')
        p = self.rollback(gate=self.GATE, jobs=("unit-tests@50",))
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        (args,) = self.gate_args()
        self.assertEqual(args[args.index("job"):args.index("job") + 2], ["job", "unit-tests"], "the gate gets the key, never `unit-tests@50`")
        self.assertEqual(args[args.index("--split") + 1], "50")
        self.assertNotIn("--baseline-until", args)
        self.assertEqual(args[args.index("--since") + 1], "2026-11-27T00:00:00Z")
        self.assertIn("--canary", args)
        self.assertNotIn("unit-tests@50", args)

    def test_a_plain_job_still_passes_its_baseline_until_and_no_split(self):
        self.listing('["test-go","unit-tests"]')
        p = self.rollback(gate=self.GATE, jobs=("unit-tests",))
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        (args,) = self.gate_args()
        self.assertEqual(args[args.index("--baseline-until") + 1], "2026-11-27T00:00:00Z")
        self.assertNotIn("--split", args)

    def test_a_rollback_removes_the_split_entry_and_leaves_the_other_jobs(self):
        self.listing('["test-go","unit-tests@50"]')
        p = self.rollback(gate=self.ROLL, jobs=("unit-tests@50",))
        self.assertEqual(self.left(), ["test-go"], (p.stdout, p.stderr))
        self.assertEqual([args for _, args in self.writes()], ['variable set SUPERCI_JOBS -R Authentic-Intelligence/megpt-mono --body ["test-go"]'])
        self.assertIn("SUPERCI_JOBS was", p.stdout)

    def test_a_rollback_takes_out_every_entry_of_the_key_and_no_other_key(self):
        self.listing('["test-go","unit-tests","unit-tests@90","unit-tests-x@50","other@10","@50"]')
        p = self.rollback(gate=self.ROLL, jobs=("unit-tests@50",))
        self.assertEqual(self.left(), ["test-go", "unit-tests-x@50", "other@10", "@50"], (p.stdout, p.stderr))

    def test_a_split_job_is_still_listed_when_the_variable_holds_it_at_another_percent(self):
        self.listing('["test-go","unit-tests@10"]')
        p = self.rollback(gate=self.GATE, jobs=("unit-tests@50",))
        self.assertEqual(len(self.gate_args()), 1, (p.stdout, p.stderr))

    def test_a_job_the_variable_no_longer_lists_is_not_checked(self):
        self.listing('["test-go","unit-tests-x@50"]')
        p = self.rollback(gate=self.GATE, jobs=("unit-tests@50",))
        self.assertEqual(self.gate_args(), [], "unit-tests-x is another key")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))

    def test_a_split_job_another_watch_already_took_out_is_not_this_watch_s_rollback(self):
        # reads 1 (the probe) and 2 (the tick's) list it at @10; the rollback's re-read (3) lists only another job
        self.gh_prefix("""case "$*" in *actions/variables/SUPERCI_JOBS*) n=$(($(cat "$GHLOG.nreads" 2>/dev/null || echo 0)+1)); echo $n > "$GHLOG.nreads"
  if [ $n -ge 3 ]; then echo '["test-go"]'; else echo '["test-go","unit-tests@10"]'; fi; exit 0 ;; esac""")
        p = self.rollback(gate=self.ROLL, jobs=("unit-tests@50",), lasts=4, STOP_ON_ROLLBACK="1")
        self.assertEqual(p.returncode, 0, "nothing was rolled back here")
        self.assertEqual(self.writes(), [])
        self.assertIn("unit-tests@50 is no longer in SUPERCI_JOBS", p.stdout)

    def test_a_split_that_is_not_ten_fifty_or_ninety_is_refused_as_a_job(self):
        for bad in ("unit-tests@33", "unit-tests@", "unit-tests@50@90", "@50"):
            p = self.rollback(gate=self.GATE, jobs=(bad,))
            self.assertEqual(p.returncode, 2, (bad, p.stdout, p.stderr))
            self.assertIn("@10, @50 or @90", p.stderr, bad)
        self.assertEqual(self.gate_args(), [])

    def test_set_takes_split_keys(self):
        oks = ('["test-go","unit-tests@50"]', '["*"]', '["unit-tests@10","test-go"]', '["test-go","unit-tests"]')
        for ok in oks:
            p = self.helper(ok)
            self.assertEqual(p.returncode, 0, (ok, p.stdout, p.stderr))
        self.assertEqual([a.split("--body ", 1)[1] for _, a in self.writes()], list(oks))

    def test_set_refuses_a_split_that_is_not_ten_fifty_or_ninety_with_a_clear_line_and_no_call(self):
        for bad, entry in (('["test-go","unit-tests@33"]', "unit-tests@33"), ('["unit-tests@"]', "unit-tests@"), ('["unit-tests@50@90"]', "unit-tests@50@90"),
                           ('["unit-tests@5"]', "unit-tests@5"), ('["unit-tests@100"]', "unit-tests@100"), ('["unit-tests@fifty"]', "unit-tests@fifty"),
                           ('["*@50"]', "*@50"), ('["@50"]', "@50")):
            p = self.helper(bad)
            self.assertEqual(p.returncode, 2, (bad, p.stdout, p.stderr))
            self.assertIn("@10, @50 or @90", p.stderr, bad)
            self.assertIn(entry, p.stderr, "the line names the entry it refused")
        self.assertEqual(self.gh_calls(), [], "refused before any call")

    def test_unset_is_unchanged(self):
        self.listing('["test-go","unit-tests@50"]')
        p = subprocess.run(["bash", os.path.join(HERE, "canary.sh"), "unset"], env=dict(self.env, SUPERCI_APP_TOKEN_CMD=TOKEN_SCOPED), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertFalse(os.path.exists(self.env["JOBS_FILE"]))


# ---------------------------------------------------------------------------------------------------------------------
# A split's wall row is judged per shard: each shard's superci median against its Blacksmith median, a run-permutation test of the mean of the log ratios.
# ---------------------------------------------------------------------------------------------------------------------

# What the gate names, read with a fallback so that the tests fail at an assertion, not at an AttributeError, against a gate that has no such constant.
MIN_SHARDS, SHARD_RUNS = getattr(G, "MIN_PAIRED_SHARDS", 8), getattr(G, "MIN_SHARD_RUNS", 10)
_jids = iter(range(10 ** 7, 10 ** 8))


def shard_job(run, shard, cpus, fleet_name, wall, queue=1.0, ok=True, base=1_000_000.0):
    """A REST job of one shard of a matrix run, named as megpt-mono's unit-tests legs are: `unit-tests (<shard>, <fleet's label>, <cpus>)`."""
    label = f"superci-{cpus}cpu" if fleet_name == "superci" else f"blacksmith-{cpus}vcpu-ubuntu-2404"
    at = base + run
    return gh_job(next(_jids), run, 1, "success" if ok else "failure", at, at + queue, at + queue + wall, fleet=fleet_name, name=f"unit-tests ({shard}, {label}, {cpus})")


def split_obs(jobs):
    return [o for o in (G.is_obs(j, {}) for j in jobs) if o]


def rw(r):
    """The weight of run `r` of a half, the same on both halves (so a ratio of medians over the same runs is the ratio it was built with): a few percent between
    runs, in steps of 1 s of a 60 s leg (the stamps of a job are whole seconds). A run-permutation test cannot tell a half from the other when every leg of
    a half has one wall: assignments that swap a few runs then all tie with the observed one."""
    return 1.0 + (5 if r < 2 else (r * 11) % 17 % 5) / 60


def simulated_halves(seed, n_runs, regression=1.0, s_slow_share=1.0, b_slow_share=0.55, slow=12, fast=24, run_sigma=0.04, leg_sigma=0.08, shard_sigma=0.03,
                     tail_share=0.0, tail_mult=1.5, tail_sizes=(4, 8), run_tail_share=0.0, run_tail_mult=1.3):
    """(S, B): the two halves of one window of unit-tests runs, `n_runs` a side. Every run has `slow` shards of about 100 s (the 4cpu ones) and `fast` of
    about 55 s (the 8cpu ones). A slow leg is in the half with the chance `*_slow_share` (the legs not yet finished when the window is read are in
    neither), so the defaults give superci a third slow legs and Blacksmith a fifth: the leg mixes of the Nov 28 09:24Z check. A run shares a
    factor across its legs and a fleet one across a shard's. `regression` multiplies every superci wall: 1.0 is the same distribution on both halves.
    `tail_share` of superci's legs of the `tail_sizes` (cpus) are `tail_mult` times slower, the rest as they were: a cold-machine tail, with every median in place.
    `run_tail_share` of the runs of BOTH halves are `run_tail_mult` times slower in every leg (a big PR): a heavy tail of the run factor, which the halves share
    and which makes the shards' ratios move together. Drawn only when asked for, so the seeds of the other tests keep their windows."""
    rng = random.Random(seed)
    factor = {(f, i): rng.lognormvariate(0, shard_sigma) for f in ("superci", "blacksmith") for i in range(slow + fast)}
    halves = {}
    for fleet_name, share, mult, first in (("superci", s_slow_share, regression, 1000), ("blacksmith", b_slow_share, 1.0, 2000)):
        jobs = []
        for r in range(n_runs):
            run_factor = rng.lognormvariate(0, run_sigma)
            if run_tail_share and rng.random() < run_tail_share:
                run_factor *= run_tail_mult
            for i in range(slow + fast):
                is_slow = i < slow
                if is_slow and rng.random() >= share:
                    continue
                wall = (100.0 if is_slow else 55.0) * mult * run_factor * factor[(fleet_name, i)] * rng.lognormvariate(0, leg_sigma)
                cpus = 4 if is_slow else 8
                if tail_share and fleet_name == "superci" and cpus in tail_sizes and rng.random() < tail_share:
                    wall *= tail_mult
                jobs.append(shard_job(first + r, i + 1, cpus, fleet_name, wall))
        halves[fleet_name] = split_obs(jobs)
    return halves["superci"], halves["blacksmith"]


def want(rows, name):
    """rows[name], or a failed assertion that names the rows there are."""
    if name not in rows:
        raise AssertionError(f"no {name!r} row among {list(rows)}")
    return rows[name]


def verdict_of(S, B, ceiling=165.0):
    rows = G.evaluate_job(S, B, ceiling, [0.5] * 10, split=True)
    return rows_by_name(rows), G.canary_verdict(rows, {})


def run_sim(seeds, n_runs, **kw):
    """{seed: the canary's reasons}."""
    return {seed: verdict_of(*simulated_halves(seed, n_runs, **kw))[1] for seed in seeds}


def load_split_fixture():
    """fixtures/split-0924.json as (REST runs for SplitWindow.run_gate, the listener's records, since, now): the `unit-tests@50` canary's window of
    Nov 28, 09:12:46Z to 09:23:33Z, whose check read GitHub's legs of every run in it and the records of the superci legs. It rolled the split back on
    `wall p50: 57.4 s vs <= B p50 57.0 s`. Legs are as the rest listing gave them at `now`: a leg still running has no end. head_sha and head_branch are made up."""
    with open(os.path.join(HERE, "fixtures", "split-0924.json")) as fh:
        d = json.load(fh)
    since, now = T.ts(d["since"]), T.ts(d["now"])
    runs = collections.OrderedDict()
    for jid, run, name, created, started, completed, conclusion, runner, label in d["legs"]:
        iso = lambda sec: None if sec is None else T.iso(since + sec)
        j = {"id": jid, "run_id": run, "run_attempt": 1, "name": name, "conclusion": conclusion, "status": "completed" if completed is not None else "in_progress",
             "head_sha": f"sha{run}", "head_branch": "pr", "created_at": iso(created), "started_at": iso(started), "completed_at": iso(completed),
             "runner_name": runner, "labels": [label], "runner_group_name": T.SUPERCI_RUNNER_GROUP if runner.startswith("superci-") else "Default", "steps": []}
        runs.setdefault(run, []).append(j)
    rest = [(rid, "pr", "failure" if any(j["conclusion"] == "failure" for j in js) else "success", js) for rid, js in runs.items()]
    return rest, d["records"], d["since"], now


class PerShardKey(unittest.TestCase):
    def test_the_same_shard_on_both_fleets_has_one_key(self):
        self.assertTrue(hasattr(G, "shard_key"))
        key = G.shard_key
        self.assertEqual(key("unit-tests (11, superci-8cpu, 8)"), key("unit-tests (11, blacksmith-8vcpu-ubuntu-2404, 8)"))
        self.assertEqual(key("unit-tests (1, superci-4cpu, 4)"), key("unit-tests (1, blacksmith-4vcpu-ubuntu-2404, 4)"))
        self.assertNotEqual(key("unit-tests (1, superci-8cpu, 8)"), key("unit-tests (2, superci-8cpu, 8)"))
        self.assertEqual(key("unit-tests (25, superci-8cpu, 1)"), key("unit-tests (25, blacksmith-8vcpu-ubuntu-2404, 1)"))
        self.assertNotEqual(key("unit-tests (25, superci-8cpu, 1)"), key("unit-tests (25, superci-8cpu, 8)"))
        self.assertEqual(key("test-go"), "test-go", "a name with no fleet label is its own key")


def run_halves(s_runs, b_runs, shards=10, base=60.0, cpus=8):
    """(S, B): `shards` shards of one size; run i of a half has the wall `base` x its factor in every shard (a factor per run, the run's weight). Run ids are
    1000 + i on superci and 2000 + i on Blacksmith."""
    mk = lambda fleet_name, first, factors: split_obs([shard_job(first + r, i + 1, cpus, fleet_name, base * f) for r, f in enumerate(factors) for i in range(shards)])
    return mk("superci", 1000, s_runs), mk("blacksmith", 2000, b_runs)


def one_size(obs, size="8cpu"):
    return [o for o in obs if G.shard_size(o.name) == size]


def keys_of(obs):
    return {G.shard_key(o.name) for o in obs}


def power_halves(rnd, fleet, runs, f4, f8, base_run):
    """One half of #91's round 2 power setup: 24 4cpu shards of about 100 s and 28 8cpu shards of about 55 s (a fixed spread of 0 to 10% over the shards), a run
    factor of 4% and a leg factor of 9%, and `f4` and `f8` scaling the whole half. superci is the half `f4` and `f8` are given for."""
    out, jid = [], 0
    for r in range(runs):
        run_factor = math.exp(rnd.gauss(0, 0.04))
        for cpus, count, base, f in ((4, 24, 100, f4), (8, 28, 55, f8)):
            for s in range(count):
                label = f"superci-{cpus}cpu" if fleet == "superci" else f"blacksmith-{cpus}vcpu-ubuntu-2404"
                wall = base * (1 + 0.1 * (s % 5) / 5) * run_factor * f * math.exp(rnd.gauss(0, 0.09))
                jid += 1
                out.append(G.Obs(base_run * 10000 + jid, base_run + r, "", "", fleet, True, 1.0, wall, name=f"unit-tests ({s}, {label}, {cpus})"))
    return out


class RunPermutation(unittest.TestCase):
    def p(self, S, B, margin=0.0, pct=50, alpha=0.01, **kw):
        self.assertTrue(hasattr(G, "permutation_p"))
        return G.permutation_p(one_size(S), one_size(B), 165.0, keys_of(one_size(S)), margin, pct, alpha, "test", **kw)

    def test_two_runs_a_side_one_in_six_assignments_are_as_slow_as_the_observed(self):
        self.assertTrue(hasattr(G, "permutation_p"))
        p = self.p(*run_halves([2.0, 2.0], [1.0, 1.0]), stop_early=False)
        self.assertAlmostEqual(p, 1 / 6, delta=0.03, msg="C(4, 2) = 6 assignments of the four runs, and only the observed one has both superci runs on the slow side")
        self.assertAlmostEqual(self.p(*run_halves([1.0, 1.0], [2.0, 2.0]), stop_early=False), 1.0, delta=0.01, msg="every other assignment is at least as slow")

    def test_a_slowdown_in_every_run_has_a_p_value_under_the_false_rollback_rate_and_over_one_in_the_draws(self):
        self.assertTrue(hasattr(G, "PERMUTATIONS"))
        S, B = run_halves([1.2 + 0.01 * i for i in range(10)], [1.0 + 0.01 * i for i in range(10)])
        p = self.p(S, B, margin=0.05, stop_early=False)
        self.assertTrue(1 / (1 + G.PERMUTATIONS) <= p <= 0.01, p)
        self.assertGreaterEqual(self.p(S, B, margin=0.05, permutations=99), 1 / 100, "a p-value of n draws is at least 1 / (1 + n)")

    def test_the_legs_of_a_run_move_together(self):
        # Five of ten superci runs and two of ten Blacksmith runs are 1.3x slower in every one of 10 shards: every shard's median ratio is 1.15x, and a
        # signed-rank test of the ten shards reads that as ten independent samples (p = 2^-10). The slow runs are seven of twenty, and five or more of
        # them fall on one side with chance (C(7,5) C(13,5) + C(7,6) C(13,4) + C(7,7) C(13,3)) / C(20,10) = 0.175.
        S, B = run_halves([1.3] * 5 + [1.0] * 5, [1.3] * 2 + [1.0] * 8)
        self.assertAlmostEqual(self.p(S, B, margin=0.05, stop_early=False), 0.175, delta=0.03)
        rows, reasons = verdict_of(S, B)
        self.assertEqual((want(rows, G.SHARD_ROW).status, want(rows, G.TAIL_ROW).status, reasons), (G.PASS, G.PASS, []), "a window whose slow runs landed on one half is not a regression")

    def test_the_same_window_has_the_same_p_however_it_is_listed_and_a_different_one_has_another(self):
        self.assertTrue(hasattr(G, "permutation_p"))
        S, B = simulated_halves(3, 12, regression=1.04)
        S8, B8 = one_size(S), one_size(B)
        keys = keys_of(S8)
        p = lambda s, b, row="x": G.permutation_p(s, b, 165.0, keys, G.WALL_MARGIN, 50, 0.005, row, stop_early=False)
        first = p(S8, B8)
        self.assertEqual(first, p(S8, B8), "a rerun of the window")
        self.assertEqual(first, p(S8[::-1], B8[::-1]), "the same legs in another order")
        self.assertNotEqual(first, p(S8, B8, row="another row"), "the draws are seeded from the row and the window: not one stream for every row")
        S2, B2 = simulated_halves(4, 12, regression=1.04)
        self.assertNotEqual(first, G.permutation_p(one_size(S2), one_size(B2), 165.0, keys, G.WALL_MARGIN, 50, 0.005, "x", stop_early=False))

    def test_stopping_the_draws_at_a_pass_changes_no_verdict(self):
        for seed in range(30):
            S, B = simulated_halves(seed, 12, regression=1.09)
            for pct, margin in ((50, G.WALL_MARGIN), (90, G.TAIL_MARGIN)):
                full = self.p(S, B, margin=margin, pct=pct, alpha=0.005, stop_early=False)
                early = self.p(S, B, margin=margin, pct=pct, alpha=0.005)
                self.assertEqual(full <= 0.005, early <= 0.005, (seed, pct, full, early))
                if full <= 0.005:
                    self.assertEqual(full, early, "a failing p has every draw made")

    def test_a_side_with_no_run_or_no_paired_shard_has_nothing_to_permute(self):
        S, B = run_halves([1.0] * 3, [1.0] * 3)
        self.assertEqual(self.p(S, []), 1.0)
        self.assertEqual(self.p([], B), 1.0)
        self.assertEqual(G.permutation_p(S, B, 165.0, set(), 0.0, 50, 0.01, "x"), 1.0)

    def test_the_rows_name_the_test_in_their_threshold_and_print_its_p(self):
        S, B = simulated_halves(0, 12, regression=1.2)
        rows, _ = verdict_of(S, B)
        for name, shard in (("wall (per shard)", "median"), ("wall tail (per shard)", "p90")):
            r = want(rows, name)
            self.assertTrue(r.threshold.startswith("run-permutation p > 0.01 that per-shard " + shard), r.threshold)
            self.assertNotIn("Wilcoxon", r.threshold)
            self.assertRegex(r.value, r"\(p = [0-9.e-]+\)")

    def test_a_window_read_again_has_the_same_rows(self):
        S, B = simulated_halves(5, 24, tail_share=0.15)
        a, b = verdict_of(S, B)[0], verdict_of(list(S), list(B))[0]
        self.assertEqual({k: (r.value, r.status, r.note, r.detail) for k, r in a.items()}, {k: (r.value, r.status, r.note, r.detail) for k, r in b.items()})


class PerShardWall(unittest.TestCase):
    def halves(self, ratio, shards=10, runs=None, fast=60.0):
        """`shards` shards of `runs` runs on each fleet: superci's walls `ratio` times Blacksmith's, every shard alike."""
        runs = runs or SHARD_RUNS
        s = [shard_job(1000 + r, i + 1, 8, "superci", fast * ratio * rw(r)) for r in range(runs) for i in range(shards)]
        b = [shard_job(2000 + r, i + 1, 8, "blacksmith", fast * rw(r)) for r in range(runs) for i in range(shards)]
        return split_obs(s), split_obs(b)

    def test_a_split_has_one_wall_row_per_shard_and_no_pooled_wall_rows(self):
        rows, _ = verdict_of(*self.halves(1.0))
        self.assertIn("wall (per shard)", rows)
        self.assertNotIn("wall p50", rows)
        self.assertNotIn("wall p90", rows)
        self.assertNotIn("wall (per shard)", G.ROLLBACK_ROWS, "report-only in a split: queue + wall is the rollback row")
        self.assertEqual(want(rows, "wall (per shard)").status, G.PASS, want(rows, "wall (per shard)"))
        self.assertIn("over 10 shards", want(rows, "wall (per shard)").value)

    def test_a_job_that_is_not_split_keeps_its_pooled_rows_and_has_no_shard_row(self):
        S, B = self.halves(1.0)
        rows = rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10))
        self.assertIn("wall p50", rows)
        self.assertIn("wall p90", rows)
        self.assertNotIn("wall (per shard)", rows)

    def test_slower_beyond_the_margin_in_every_shard_fails_and_rolls_back(self):
        rows, reasons = verdict_of(*self.halves(1.20))
        self.assertEqual(want(rows, "wall (per shard)").status, G.FAIL, want(rows, "wall (per shard)"))
        self.assertEqual([r.split(":")[0] for r in reasons], ["queue + wall (per shard)", "queue + wall tail (per shard)"], "+20% everywhere is a slower queue + wall, median and tail; the wall rows only report: " + str(reasons))

    def test_slower_but_inside_the_margin_is_not_a_failure(self):
        rows, reasons = verdict_of(*self.halves(1.04))
        self.assertEqual((want(rows, "wall (per shard)").status, reasons), (G.PASS, []), want(rows, "wall (per shard)"))

    # Review of #91: one test over every shard let a faster 8cpu set hide a slower 4cpu one (4cpu +30%, 8cpu at 0.905: 15 of 100 caught at 12 runs a half).
    def test_a_slower_size_is_not_hidden_by_a_faster_one(self):
        s = split_obs([shard_job(1000 + r, i + 1, 4, "superci", 130.0 * rw(r)) for r in range(SHARD_RUNS) for i in range(12)]
                      + [shard_job(1000 + r, i + 1, 8, "superci", 50.0 * rw(r)) for r in range(SHARD_RUNS) for i in range(12, 40)])
        b = split_obs([shard_job(2000 + r, i + 1, 4, "blacksmith", 100.0 * rw(r)) for r in range(SHARD_RUNS) for i in range(12)]
                      + [shard_job(2000 + r, i + 1, 8, "blacksmith", 55.25 * rw(r)) for r in range(SHARD_RUNS) for i in range(12, 40)])
        rows, reasons = verdict_of(s, b)
        r = want(rows, "wall (per shard)")
        self.assertEqual(r.status, G.FAIL, r)
        self.assertIn("slower than chance allows on 4cpu", r.note)
        self.assertNotIn("8cpu (", r.note)
        self.assertEqual([x.split(":")[0] for x in reasons], ["queue + wall (per shard)", "queue + wall tail (per shard)"], "the slower size's queue + wall, median and tail, are over their margins: " + str(reasons))

    def test_a_size_with_too_few_shards_is_not_judged_but_the_others_are(self):
        s = split_obs([shard_job(1000 + r, i + 1, 4, "superci", 300.0) for r in range(SHARD_RUNS) for i in range(3)]
                      + [shard_job(1000 + r, i + 1, 8, "superci", 55.0) for r in range(SHARD_RUNS) for i in range(3, 13)])
        b = split_obs([shard_job(2000 + r, i + 1, 4, "blacksmith", 100.0) for r in range(SHARD_RUNS) for i in range(3)]
                      + [shard_job(2000 + r, i + 1, 8, "blacksmith", 55.0) for r in range(SHARD_RUNS) for i in range(3, 13)])
        r = want(verdict_of(s, b)[0], "wall (per shard)")
        self.assertEqual(r.status, G.PASS, r)
        self.assertIn("4cpu 3.000x over 3 (under 8: not judged)", r.value)

    def test_faster_is_never_a_failure(self):
        rows, reasons = verdict_of(*self.halves(0.7))
        self.assertEqual((want(rows, "wall (per shard)").status, reasons), (G.PASS, []))

    def test_a_job_under_the_minimum_shards_waits_for_the_runs_its_power_needs_and_sends_nothing_back(self):
        # A job of 7 shards is judged on all 7 (its own count), but only once its runs catch a true 15% slowdown at 0.95 power: 10 runs a half are short.
        rows, reasons = verdict_of(*self.halves(1.5, shards=MIN_SHARDS - 1))
        r = want(rows, "wall (per shard)")
        self.assertEqual(r.status, G.NOISE, r)
        self.assertRegex(r.note, r"not enough runs yet: no size has the runs a half its legs need \(8cpu: 10 and 10 of \d+; under 8 shards")
        self.assertEqual(reasons, [])
        rows, reasons = verdict_of(*self.halves(1.5, shards=MIN_SHARDS))
        self.assertEqual(want(rows, "wall (per shard)").status, G.FAIL, "the minimum itself judges")

    def test_a_shard_on_one_half_only_is_not_paired(self):
        S, B = self.halves(1.5, shards=MIN_SHARDS)
        extra = split_obs([shard_job(1000 + r, 99, 8, "superci", 500.0) for r in range(8)])
        rows, _ = verdict_of(S + extra, B)
        r = want(rows, "wall (per shard)")
        self.assertIn(f"over {MIN_SHARDS} shards", r.value)
        self.assertIn("1 on superci only", r.detail[0])

    def test_a_shard_of_one_size_is_not_paired_with_another_size_s_leg(self):
        s = split_obs([shard_job(1000 + r, i + 1, 4, "superci", 100.0) for r in range(6) for i in range(12)])
        b = split_obs([shard_job(2000 + r, i + 1, 8, "blacksmith", 50.0) for r in range(6) for i in range(12)])
        r = want(verdict_of(s, b)[0], "wall (per shard)")
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("0 shards paired", r.value)

    def test_the_detail_lists_ten_worst_shards_first_and_counts_the_rest(self):
        S, B = split_obs([shard_job(1000 + r, i + 1, 8, "superci", (120.0 if i == 2 else 60.0) * rw(r)) for r in range(SHARD_RUNS) for i in range(14)]), self.halves(1.0, shards=14)[1]
        r = want(verdict_of(S, B)[0], "wall (per shard)")
        shards = [l for l in r.detail if l.startswith("unit-tests (")]
        self.assertEqual(len(shards), 10)
        self.assertTrue(shards[0].startswith("unit-tests (3, "), shards[0])
        self.assertRegex(shards[0], r"= 2\.000x$")
        ratios = [float(re.search(r"= (\d+\.\d+)x$", l).group(1)) for l in shards]
        self.assertEqual(ratios, sorted(ratios, reverse=True))
        self.assertIn("... and 4 more", r.detail[-1])

    def test_a_half_under_the_minimum_runs_is_no_comparison_yet(self):
        S, B = self.halves(1.5, runs=G.MIN_RUNS - 1)
        r = want(verdict_of(S, B)[0], "wall (per shard)")
        self.assertEqual(r.status, G.NOISE, r)

    def test_the_verdict_counts_the_shard_row_from_its_minimum_runs_and_the_ceiling_row_from_twenty(self):
        fail = lambda n: [G.Row("n (superci runs)", str(n), ">= 5", G.PASS), G.Row("wall (per shard)", "x", "y", G.FAIL), G.Row("queue + wall (per shard)", "x", "y", G.FAIL), G.Row("wall p90 (ceiling)", "x", "y", G.FAIL)]
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(fail(SHARD_RUNS - 1), {})], [])
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(fail(SHARD_RUNS), {})], ["queue + wall (per shard)"], "the wall row's FAIL is report-only")
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(fail(20), {})], ["queue + wall (per shard)", "wall p90 (ceiling)"])
        noted = [G.Row("n (superci runs)", "9", ">= 5", G.PASS), G.Row("queue + wall (per shard)", "x", "y", G.FAIL, "no Blacksmith runs enough to compare yet: 3, under 5")]
        self.assertEqual(G.canary_verdict(noted, {}), [])

    def test_the_ceiling_still_judges_superci_s_wall_p90_on_its_own(self):
        S, B = self.halves(1.0, runs=20)
        rows, reasons = verdict_of(S, B, ceiling=59.0)
        self.assertEqual(want(rows, "wall p90 (ceiling)").status, G.FAIL, want(rows, "wall p90 (ceiling)"))
        self.assertEqual(want(rows, "wall (per shard)").status, G.PASS)
        self.assertEqual([r.split(":")[0] for r in reasons], ["wall p90 (ceiling)"])
        rows, reasons = verdict_of(S, B, ceiling=200.0)
        self.assertEqual((want(rows, "wall p90 (ceiling)").status, reasons), (G.PASS, []))
        self.assertNotIn("wall p90 (ceiling)", verdict_of(S, B, ceiling=None)[0], "a job with no ceiling has no ceiling row")

    def test_the_queue_rows_stay_pooled_and_the_failures_row_stays(self):
        rows, _ = verdict_of(*self.halves(1.0))
        for name in ("queue wait p50", "queue wait p90", "failures (superci)", "n (superci runs)", "unexplained p50 (timeline)"):
            self.assertIn(name, rows)


class FalseRollbackAndPower(unittest.TestCase):
    SEEDS = range(200)

    def test_the_halves_of_one_distribution_with_different_leg_mixes_almost_never_roll_back(self):
        S0, B0 = simulated_halves(0, 12)
        share = lambda obs: sum(1 for o in obs if o.wall > 77.0) / len(obs)
        self.assertTrue(0.28 <= share(S0) <= 0.38 and 0.17 <= share(B0) <= 0.27, f"the halves have a third and a fifth slow legs: {share(S0):.2f}, {share(B0):.2f}")
        got = run_sim(self.SEEDS, 12)
        rolled = sorted(s for s, reasons in got.items() if reasons)
        self.assertLessEqual(len(rolled) / len(self.SEEDS), 0.02, f"{len(rolled)} of {len(self.SEEDS)} seeds rolled back: {rolled[:10]} {got[rolled[0]] if rolled else ''}")

    def test_a_twenty_percent_regression_on_the_same_shards_rolls_back_on_the_queue_plus_wall_row_within_twenty_runs(self):
        for seed in range(20):
            S, B = simulated_halves(seed, 20, regression=1.20)
            first = None
            for n in range(G.MIN_RUNS, 21):
                keep = lambda obs, base: [o for o in obs if o.run_id - base < n]
                reasons = verdict_of(keep(S, 1000), keep(B, 2000))[1]
                if reasons:
                    first = n
                    break
            self.assertIsNotNone(first, f"seed {seed}: no rollback by 20 runs a side")
            self.assertTrue(reasons[0].startswith("queue + wall"), "the first row to roll it back is the median or the tail of queue + wall, never a wall row: " + str((seed, reasons)))

    def test_the_old_pooled_p50_row_failed_most_of_those_same_halves(self):
        over = 0
        for seed in range(40):
            S, B = simulated_halves(seed, 12)
            over += T.q(G.wall_sample(S, 165.0), 50) > T.q(G.wall_sample(B, 165.0), 50)
        self.assertGreaterEqual(over, 24, "the premise: with a third slow legs against a fifth, superci's pooled p50 is over Blacksmith's in most seeds, and at_most failed any excess")


# ---------------------------------------------------------------------------------------------------------------------
# A job with fewer shards than MIN_PAIRED_SHARDS (test-go has 1, verify-tools 3, mind-snapshot 4) is judged on all of its shards, once each half has the runs
# that catch a true POWER_SLOWDOWN at POWER: never a weaker test, only more runs before a verdict (POWER in gate.py).
# ---------------------------------------------------------------------------------------------------------------------

def small_job_halves(seed, runs, slow, shards=1, run_sigma=0.02, leg_sigma=0.02, base=300.0, queue=5.0):
    """(S, B) of one window of a job with `shards` legs a run, `runs` runs a half, superci's legs `slow` times Blacksmith's: each run a lognormal weight
    (run_sigma) shared by its legs, each leg its own (leg_sigma). A 1-shard job's legs are named as test-go's, with its size from the runner label."""
    rng = random.Random(seed)
    halves = []
    jid = 1
    for fleet, mult, first in (("superci", slow, 10_000), ("blacksmith", 1.0, 20_000)):
        obs = []
        for r in range(runs):
            weight = rng.gauss(0, run_sigma)
            for i in range(shards):
                obs.append(G.Obs(job_id=jid, run_id=first + r, sha="s", branch="pr", fleet=fleet, ok=True, queue=queue,
                                 wall=base * mult * math.exp(weight + rng.gauss(0, leg_sigma)), name="test-go" if shards == 1 else f"mind-snapshot ({i})", size="4cpu"))
                jid += 1
        halves.append(obs)
    return halves


def e2e_statuses(seeds, runs, slow, **kw):
    """{row: Counter of statuses} of the two queue + wall rows over `seeds` windows."""
    out = {G.E2E_ROW: collections.Counter(), G.E2E_TAIL_ROW: collections.Counter()}
    for seed in range(seeds):
        S, B = small_job_halves(seed, runs, slow, **kw)
        out[G.E2E_ROW][G.e2e_row(S, B, 600.0).status] += 1
        out[G.E2E_TAIL_ROW][G.e2e_tail_row(S, B, 600.0).status] += 1
    return out


POWER = getattr(G, "POWER", 0.95)


class SmallJobFloor(unittest.TestCase):
    def test_a_one_shard_job_with_ten_runs_a_half_is_judged(self):
        S, B = small_job_halves(1, SHARD_RUNS, 1.0, run_sigma=0.004, leg_sigma=0.004)
        for row in (G.e2e_row(S, B, 600.0), G.e2e_tail_row(S, B, 600.0)):
            self.assertEqual(row.status, G.PASS, f"{row.name}: {row.value} | {row.note}")
            self.assertEqual([(x.size, x.shards, x.judged, getattr(x, "floor", None)) for x in row.sizes], [("4cpu", 1, True, 1)], row.name)

    def test_a_one_shard_job_whose_spread_needs_more_runs_waits_for_them(self):
        S, B = small_job_halves(1, SHARD_RUNS, 1.0, run_sigma=0.06, leg_sigma=0.11)
        r = G.e2e_row(S, B, 600.0)
        self.assertEqual(r.status, G.NOISE, r)
        self.assertTrue(r.sizes and r.sizes[0].short_runs, f"short of runs, not of shards: {r.value} | {r.note}")
        need = r.sizes[0].short_runs[2]
        self.assertGreater(need, SHARD_RUNS, "at the Nov 28 spreads ten runs a half cannot catch 15% at 0.95 power")
        self.assertIn(f"4cpu: 10 and 10 of {need}; under 8 shards, the runs that catch a true 15% slowdown at 0.95 power", r.note)
        self.assertIn(f"(10 and 10 runs with 4cpu legs, under {need} a half: not judged)", r.value)

    def test_the_run_need_is_the_one_sided_two_sample_size_at_the_spreads_upper_bound(self):
        self.assertTrue(hasattr(G, "runs_for_power") and hasattr(G, "spread_bound"), "the gate derives a job's run need from its power")
        z = __import__("statistics").NormalDist().inv_cdf
        d = math.log(1.15 / 1.10)
        self.assertEqual(G.runs_for_power(0.05, G.E2E_MARGIN, 0.01), math.ceil(2 * (z(0.99) + z(0.95)) ** 2 * 0.05 ** 2 / d ** 2))
        self.assertGreater(G.runs_for_power(0.05, G.E2E_MARGIN, 0.005), G.runs_for_power(0.05, G.E2E_MARGIN, 0.01), "a smaller alpha needs more runs")
        self.assertGreater(G.spread_bound(0.05, 20), G.spread_bound(0.05, 80), "the bound tightens with runs")
        self.assertGreater(G.spread_bound(0.05, 80), 0.05)
        self.assertIsNone(G.spread_bound(0.05, 4))

    def test_a_true_15_percent_slowdown_is_caught_at_the_stated_power(self):
        # 100 windows of a 1-shard job, 60 runs a half, superci 15% slower: a judged window FAILs at POWER or more, and the median row judges nearly all.
        got = e2e_statuses(100, 60, 1.15)
        for name, c in got.items():
            judged = c[G.PASS] + c[G.FAIL]
            self.assertGreater(judged, 0, (name, c))
            self.assertGreaterEqual(c[G.FAIL] / judged, POWER, (name, c))
        self.assertGreaterEqual(got[G.E2E_ROW][G.FAIL], 95, got)

    def test_a_four_shard_job_slowed_15_percent_is_caught_at_the_stated_power(self):
        c = e2e_statuses(60, 45, 1.15, shards=4, run_sigma=0.03, leg_sigma=0.04)[G.E2E_ROW]
        self.assertGreater(c[G.PASS] + c[G.FAIL], 0, c)
        self.assertGreaterEqual(c[G.FAIL] / (c[G.PASS] + c[G.FAIL]), POWER, c)
        self.assertGreaterEqual(c[G.FAIL], 57, c)

    def test_no_slowdown_passes_and_false_rolls_back_no_more_than_today(self):
        got = e2e_statuses(100, 40, 1.0)
        self.assertLessEqual(got[G.E2E_ROW][G.FAIL], round(100 * G.FALSE_ROLLBACK_RATE), got)
        self.assertGreaterEqual(got[G.E2E_ROW][G.PASS], 90, f"judged, and passed: {got}")
        self.assertLessEqual(got[G.E2E_TAIL_ROW][G.FAIL], round(100 * G.FALSE_ROLLBACK_RATE), got)
        # at exactly the margin, the test's worst case, its rate is FALSE_ROLLBACK_RATE: at most 3 of 100 (P(X >= 4) is under 2% at 1%)
        at = e2e_statuses(100, 60, 1.0 + G.E2E_MARGIN)
        self.assertLessEqual(at[G.E2E_ROW][G.FAIL], 3, at)
        self.assertGreaterEqual(at[G.E2E_ROW][G.PASS], 90, at)

    def test_a_job_of_eight_shards_or_more_keeps_the_old_rule(self):
        # A job of 8 shards (unit-tests has 28) keeps floor 8 and is judged at 10 runs a half at the Nov 28 spreads, with no power need, as before.
        S, B = small_job_halves(3, SHARD_RUNS, 1.0, shards=MIN_SHARDS, run_sigma=0.06, leg_sigma=0.11)
        r = G.e2e_row(S, B, 600.0)
        self.assertEqual([(x.judged, getattr(x, "floor", MIN_SHARDS), x.short_runs) for x in r.sizes], [(True, MIN_SHARDS, None)], r)
        self.assertTrue(hasattr(G, "shard_floor"), "the floor is the job's own shard count under the minimum")
        self.assertEqual(G.shard_floor(S, B), MIN_SHARDS)
        S7, B7 = small_job_halves(3, SHARD_RUNS, 1.0, shards=MIN_SHARDS - 1)
        self.assertEqual(G.shard_floor(S7, B7), MIN_SHARDS - 1)

    def test_a_key_under_eight_shards_can_reach_ramp_ready_and_so_be_promoted(self):
        # canaryd promotes a split on `KEEP   [ramp: ready]` (canaryd.promotable); under the 8-shard floor such a key could never get there.
        for name, shards in (("mind-snapshot", 4), ("test-go", 1)):
            S, B = small_job_halves(2, SHARD_RUNS, 1.0, shards=shards, run_sigma=0.004, leg_sigma=0.004)
            rows = G.evaluate_job(S, B, 600.0, [0.5] * 10, split=True)
            line = G.canary_line(name, 50, G.canary_verdict(rows, {}), [], [], rows)
            self.assertEqual(line, f"canary {name}@50: KEEP   [ramp: ready]", f"{shards} shards")
        S, B = small_job_halves(2, SHARD_RUNS, 1.0, run_sigma=0.06, leg_sigma=0.11)
        rows = G.evaluate_job(S, B, 600.0, [0.5] * 10, split=True)
        line = G.canary_line("test-go", 50, G.canary_verdict(rows, {}), [], [], rows)
        self.assertRegex(line, r"^canary test-go@50: KEEP   \[ramp: not ready: 4cpu queue \+ wall not judged \(10 superci and 10 Blacksmith runs with 4cpu legs, under \d+ a half\)",
                         "at the Nov 28 spreads ten runs a half are not enough: it waits for more, never a weaker test")

    def test_a_shard_of_the_job_not_paired_leaves_the_size_unjudged(self):
        S, B = small_job_halves(1, SHARD_RUNS, 1.0, shards=4, run_sigma=0.004, leg_sigma=0.004)
        B = [o for o in B if o.name != "mind-snapshot (3)"]
        r = G.e2e_row(S, B, 600.0)
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("not enough shards paired yet: no size has 4 (most: 3)", r.note)


# ---------------------------------------------------------------------------------------------------------------------
# A split's tail: a per-shard median does not see 15% of the legs on cold machines, so the p90 of each shard is judged too (TAIL_ROW).
# ---------------------------------------------------------------------------------------------------------------------

TAIL_LEGS = getattr(G, "MIN_TAIL_LEGS", 10)


class TailPerShard(unittest.TestCase):
    def halves(self, cold_runs, legs=TAIL_LEGS, shards=10, cold=1.5, base=60.0):
        """`shards` shards of `legs` runs on each fleet at `base` s, except that in superci's every shard `cold_runs` of the runs are `cold` times slower, a
        different pair of runs in each shard (a cold machine is a leg's, not a run's): every median is `base`, and the p90 is `cold` times it from two cold runs
        of ten."""
        s = [shard_job(1000 + r, i + 1, 8, "superci", base * (cold if (r - i) % legs < cold_runs else 1.0)) for r in range(legs) for i in range(shards)]
        b = [shard_job(2000 + r, i + 1, 8, "blacksmith", base) for r in range(legs) for i in range(shards)]
        return split_obs(s), split_obs(b)

    def test_a_split_has_a_tail_row_that_rolls_back_and_a_job_that_is_not_split_has_none(self):
        self.assertIn("queue + wall tail (per shard)", G.ROLLBACK_ROWS)
        self.assertNotIn("wall tail (per shard)", G.ROLLBACK_ROWS, "report-only in a split")
        S, B = self.halves(0)
        rows, reasons = verdict_of(S, B)
        for name in ("wall tail (per shard)", "queue + wall tail (per shard)"):
            r = want(rows, name)
            self.assertEqual((r.status, reasons), (G.PASS, []), r)
            self.assertIn("8cpu 1.000x over 10", r.value)
        for name in ("wall tail (per shard)", "queue + wall tail (per shard)"):
            self.assertNotIn(name, rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10)), "a job that is not split keeps wall p90 and has no tail row")

    def test_two_cold_legs_of_ten_in_every_shard_fail_the_tail_and_leave_the_median_row_passing(self):
        rows, reasons = verdict_of(*self.halves(2))
        self.assertEqual(want(rows, "wall (per shard)").status, G.PASS, "every shard's median is where it was")
        r = want(rows, "wall tail (per shard)")
        self.assertEqual(r.status, G.FAIL, r)
        self.assertIn("slower than chance allows on 8cpu (1.500x", r.note)
        self.assertIn("report-only in a split", r.note, "the wall tail row reports")
        self.assertEqual(want(rows, "queue + wall (per shard)").status, G.PASS, "every shard's median queue + wall is where it was")
        self.assertEqual(want(rows, "queue + wall tail (per shard)").status, G.FAIL)
        self.assertEqual([x.split(":")[0] for x in reasons], ["queue + wall tail (per shard)"], reasons)
        self.assertRegex(r.detail[1], r"= 1\.500x$")

    def test_one_cold_leg_of_ten_is_not_a_tail(self):
        rows, reasons = verdict_of(*self.halves(1))
        self.assertEqual((want(rows, "wall tail (per shard)").status, reasons), (G.PASS, []), "a p90 of ten legs reads one of them at a tenth of its distance")

    def test_a_tail_inside_the_margin_is_not_a_failure(self):
        rows, reasons = verdict_of(*self.halves(2, cold=1.0 + getattr(G, "TAIL_MARGIN", 0.10) / 2))
        self.assertEqual((want(rows, "wall tail (per shard)").status, reasons), (G.PASS, []))

    def test_a_shard_with_under_the_minimum_legs_on_a_half_has_no_p90(self):
        S, B = self.halves(2, legs=TAIL_LEGS - 1)
        r = want(verdict_of(S, B)[0], "wall tail (per shard)")
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("0 shards with enough legs", r.value)
        S, B = self.halves(2)
        short = split_obs([shard_job(2000 + r, 11, 8, "blacksmith", 60.0) for r in range(TAIL_LEGS - 1)] + [shard_job(1000 + r, 11, 8, "superci", 600.0) for r in range(TAIL_LEGS)])
        r = want(verdict_of(S + [o for o in short if o.fleet == "superci"], B + [o for o in short if o.fleet == "blacksmith"])[0], "wall tail (per shard)")
        self.assertIn("1 paired shards left out", r.detail[0], "the eleventh shard has nine Blacksmith legs: not judged, and said so")
        self.assertIn("8cpu 1.500x over 10 ", r.value, "the ten shards of ten legs are judged, the eleventh is not")

    def test_fewer_shards_than_the_minimum_and_fewer_runs_than_the_shard_row_needs_are_noise(self):
        rows, reasons = verdict_of(*self.halves(2, shards=MIN_SHARDS - 1))
        r = want(rows, "wall tail (per shard)")
        self.assertEqual((r.status, reasons), (G.NOISE, []), r)
        self.assertRegex(r.note, r"not enough runs yet: no size has the runs a half its legs need \(8cpu: 10 and 10 of \d+; under 8 shards", "a 7-shard job waits for its power")
        rows, reasons = verdict_of(*self.halves(2, shards=MIN_SHARDS))
        self.assertEqual(want(rows, "wall tail (per shard)").status, G.FAIL, "the minimum itself judges")
        S, B = self.halves(2)
        keep = lambda obs, base: [o for o in obs if o.run_id - base < SHARD_RUNS - 1]
        r = want(verdict_of(keep(S, 1000), keep(B, 2000))[0], "wall tail (per shard)")
        self.assertEqual(r.status, G.NOISE, r)

    def test_a_size_is_judged_apart_and_the_row_names_it(self):
        cold = lambda cpus, shard_ids: split_obs([shard_job(1000 + r, i + 1, cpus, "superci", 60.0 * (1.5 if (r - i) % TAIL_LEGS < 2 and cpus == 4 else 1.0)) for r in range(TAIL_LEGS) for i in shard_ids])
        flat = lambda cpus, shard_ids: split_obs([shard_job(2000 + r, i + 1, cpus, "blacksmith", 60.0) for r in range(TAIL_LEGS) for i in shard_ids])
        s4, s8 = cold(4, range(10)), cold(8, range(10, 20))
        rows, reasons = verdict_of(s4 + s8, flat(4, range(10)) + flat(8, range(10, 20)))
        r = want(rows, "wall tail (per shard)")
        self.assertEqual(r.status, G.FAIL, r)
        self.assertIn("on 4cpu (", r.note)
        self.assertNotIn("8cpu (", r.note)
        self.assertEqual(want(rows, "wall (per shard)").status, G.PASS)

    def test_the_verdict_counts_the_tail_row_from_the_shard_row_s_minimum_runs(self):
        fail = lambda n: [G.Row("n (superci runs)", str(n), ">= 5", G.PASS), G.Row("queue + wall (per shard)", "x", "y", G.PASS), G.Row("queue + wall tail (per shard)", "x", "y", G.FAIL)]
        self.assertEqual(G.canary_verdict(fail(SHARD_RUNS - 1), {}), [])
        self.assertEqual([r.split(":")[0] for r in G.canary_verdict(fail(SHARD_RUNS), {})], ["queue + wall tail (per shard)"])

    def test_the_halves_with_no_wall_at_all_fail_the_tail_row_as_they_fail_the_shard_row(self):
        rows = rows_by_name(G.evaluate_job([], [], 165.0, [0.5] * 10, split=True))
        self.assertEqual(want(rows, "wall tail (per shard)").status, G.FAIL)


class TailFalseRollbackAndPower(unittest.TestCase):
    SEEDS = range(200)

    def test_equal_halves_with_no_tail_almost_never_roll_back_at_twelve_and_twenty_four_runs(self):
        self.assertIn("wall tail (per shard)", verdict_of(*simulated_halves(0, 12))[0])
        for runs in (12, 24):
            got = run_sim(self.SEEDS, runs)
            rolled = sorted(s for s, reasons in got.items() if reasons)
            self.assertLessEqual(len(rolled) / len(self.SEEDS), 0.02, f"{runs} runs: {len(rolled)} of {len(self.SEEDS)} seeds rolled back: {rolled[:10]} {got[rolled[0]] if rolled else ''}")

    def test_equal_halves_with_a_tail_row_that_is_judged_pass_it(self):
        judged = sum(verdict_of(*simulated_halves(seed, 24))[0][G.TAIL_ROW].status == G.PASS for seed in range(20)) if hasattr(G, "TAIL_ROW") else 0
        self.assertEqual(judged, 20, "at 24 runs a half the equal halves are judged, and pass")

    def test_a_cold_tail_on_15_percent_of_superci_s_legs_rolls_back_by_24_runs_and_the_median_row_never_fails(self):
        seeds = range(100)
        rolled = failed_median = 0
        for seed in seeds:
            rows, reasons = verdict_of(*simulated_halves(seed, 24, tail_share=0.15))
            failed_median += want(rows, "wall (per shard)").status == G.FAIL
            if reasons:
                rolled += 1
                self.assertTrue(all(r.startswith("queue + wall tail (per shard)") for r in reasons), reasons)
        self.assertEqual(failed_median, 0, "a tail leaves the median row where it was")
        self.assertGreaterEqual(rolled / len(seeds), 0.80, f"{rolled} of {len(seeds)} seeds rolled back at 24 runs a half")

    def test_a_cold_tail_is_mostly_not_yet_caught_at_twelve_runs_but_never_by_the_median_row(self):
        rolled = sum(bool(verdict_of(*simulated_halves(seed, 12, tail_share=0.15))[1]) for seed in range(100))
        self.assertGreaterEqual(rolled, 20, "power at 12 runs: the shards have a dozen legs, and a tail of 15% is under two of them")
        self.assertEqual(want(verdict_of(*simulated_halves(0, 12, tail_share=0.15))[0], "wall (per shard)").status, G.PASS)

    def test_a_cold_tail_on_4cpu_only_rolls_back_and_names_4cpu(self):
        for seed in range(30):
            rows, reasons = verdict_of(*simulated_halves(seed, 30, tail_share=0.25, tail_sizes=(4,)))
            r = want(rows, "wall tail (per shard)")
            self.assertEqual(r.status, G.FAIL, (seed, r))
            self.assertIn("on 4cpu (", r.note)
            self.assertNotIn("8cpu (", r.note, "the clean size is not named")
            self.assertEqual([x.split(":")[0] for x in reasons], ["queue + wall tail (per shard)"], (seed, reasons))


# ---------------------------------------------------------------------------------------------------------------------
# The legs of a run share its weight, so the shards' ratios move together: the walls are judged by permuting whole runs (permutation_p).
# ---------------------------------------------------------------------------------------------------------------------

class RunLevelTail(unittest.TestCase):
    """Equal fleets, with 10% of the runs of both 1.3x slower in every leg (a big PR): chance clusters the slow runs into one half. Review of #92 measured the
    signed-rank rows rolling that back 2.7% (tail row) and 4.0% (both rows) of the time at 10 runs a half, and about 1% at 24."""
    SEEDS = range(300)

    def rates(self, runs):
        both = wall = tail = 0
        for seed in self.SEEDS:
            rows = verdict_of(*simulated_halves(seed, runs, run_tail_share=0.10))[0]
            w, t = want(rows, G.SHARD_ROW).status == G.FAIL, want(rows, G.TAIL_ROW).status == G.FAIL
            wall, tail, both = wall + w, tail + t, both + (w or t)
        return {"both rows": both, "wall (per shard)": wall, "wall tail (per shard)": tail}

    def test_equal_halves_with_a_run_level_tail_almost_never_roll_back_at_ten_twelve_and_twenty_four_runs(self):
        for runs in (10, 12, 24):
            for row, n in self.rates(runs).items():
                self.assertLessEqual(n / len(self.SEEDS), 0.02, f"{runs} runs a half, {row}: {n} of {len(self.SEEDS)} seeds rolled back")

    def test_the_halves_of_the_run_level_tail_are_judged_not_noise(self):
        rows = verdict_of(*simulated_halves(0, 10, run_tail_share=0.10))[0]
        self.assertEqual((want(rows, G.SHARD_ROW).status, want(rows, G.TAIL_ROW).status), (G.PASS, G.PASS), "ten runs a half is enough to judge, and they pass")

    def test_superci_exactly_at_the_wall_margin_is_a_false_rollback_about_as_often_as_the_rate_says(self):
        # `all +5%` of #91's round 2: the null the test is exact for. FALSE_ROLLBACK_RATE is 1%; 200 seeds and a bound of 4% leave room for sampling.
        rolled = 0
        for seed in range(200):
            rnd = random.Random(seed)
            S, B = power_halves(rnd, "superci", 12, 1 + G.WALL_MARGIN, 1 + G.WALL_MARGIN, 1000), power_halves(rnd, "blacksmith", 12, 1, 1, 5000)
            rolled += want(rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)), G.SHARD_ROW).status == G.FAIL
        self.assertLessEqual(rolled / 200, 0.04, f"{rolled} of 200")


class RunPermutationPower(unittest.TestCase):
    """What #91's round 2 measured for the signed-rank row, on its setup (24 4cpu and 28 8cpu shards, run noise 4%, leg noise 9%): a regression on one size
    is caught by 12 runs a half whatever the other size does, 100 of 100."""
    SEEDS = range(30)

    def rolled(self, runs, f4, f8):
        got = []
        for seed in self.SEEDS:
            rnd = random.Random(seed)
            S, B = power_halves(rnd, "superci", runs, f4, f8, 1000), power_halves(rnd, "blacksmith", runs, 1, 1, 5000)
            rows = rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True))
            got.append((G.canary_verdict(list(rows.values()), {}), want(rows, G.SHARD_ROW).status))
        return got

    def test_4cpu_plus_30_percent_with_8cpu_faster_is_caught_at_12_and_24_runs_a_half(self):
        for runs in (12, 24):
            got = self.rolled(runs, 1.3, 0.905)
            self.assertTrue(all(r and status == G.FAIL for r, status in got), f"{runs} runs: {sum(bool(r) for r, _ in got)} of {len(got)} rolled back")

    def test_8cpu_plus_30_percent_with_4cpu_equal_is_caught_at_12_and_24_runs_a_half(self):
        for runs in (12, 24):
            got = self.rolled(runs, 1.0, 1.3)
            self.assertTrue(all(r and status == G.FAIL for r, status in got), f"{runs} runs: {sum(bool(r) for r, _ in got)} of {len(got)} rolled back")

    def test_the_fail_names_the_size_that_is_slow(self):
        rnd = random.Random(0)
        S, B = power_halves(rnd, "superci", 12, 1.3, 0.905, 1000), power_halves(rnd, "blacksmith", 12, 1, 1, 5000)
        r = want(rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)), G.SHARD_ROW)
        self.assertIn("on 4cpu (", r.note)
        self.assertNotIn("8cpu (", r.note)


class ColdTailPowerAtThirtyRuns(unittest.TestCase):
    def test_a_cold_tail_on_15_percent_of_superci_s_legs_is_caught_by_thirty_runs_a_half(self):
        # #92: 84% at 24 runs a half. The permutation rows catch it as often at 24 (TailFalseRollbackAndPower) and, at 30, in 98% of 300 seeds.
        seeds = range(60)
        rolled = sum(bool(verdict_of(*simulated_halves(seed, 30, tail_share=0.15))[1]) for seed in seeds)
        self.assertGreaterEqual(rolled / len(seeds), 0.90, f"{rolled} of {len(seeds)}")


class TailOnTheRealWindow(unittest.TestCase):
    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp = SplitWindow.setUp
    run_gate = SplitWindow.run_gate
    line = SplitWindow.line

    def test_the_09_24z_window_keeps_and_its_tail_row_does_not_fail(self):
        rest, records, since, now = load_split_fixture()
        code, out = self.run_gate(rest, records=records, now=now, extra=["--since", since])
        self.assertEqual(code, G.KEEP, out)
        self.assertTrue(self.line(out, "canary ").startswith("canary unit-tests@50: KEEP"), self.line(out, "canary "))
        self.assertRegex(out, r"\n  (PASS|NOISE) wall tail \(per shard\)", "the row is there, and not FAIL")
        s = [o for o in (G.is_obs(G.synth_job(e), {}) for e in records) if o]
        b = [o for o in (G.is_obs(j, {}) for rid, br, c, js in rest for j in js if G.fleet_or_label(j) == "blacksmith") if o]
        pairs, _ = G.tail_pairs(s, b, 165.0, min_legs=4)
        self.assertTrue(pairs and all(r < 1 + G.TAIL_MARGIN for _, r, *_ in pairs), "even the shards of four legs a half, whose p90 is noisiest, have no tail over the margin")


class RealWindowOfNov28(unittest.TestCase):
    """The `unit-tests@50` canary of Nov 28 09:24Z, replayed from its recorded window through cmd_job."""

    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp = SplitWindow.setUp
    run_gate = SplitWindow.run_gate
    line = SplitWindow.line

    def replay(self):
        rest, records, since, now = load_split_fixture()
        return self.run_gate(rest, records=records, now=now, extra=["--since", since])

    def test_the_window_that_the_pooled_p50_rolled_back_keeps(self):
        code, out = self.replay()
        self.assertEqual(code, G.KEEP, out)
        self.assertTrue(self.line(out, "canary ").startswith("canary unit-tests@50: KEEP"), self.line(out, "canary "))
        row = self.line(out, "  PASS  wall (per shard)")
        self.assertRegex(row, r"0\.9\d\dx over 54 shards", out)
        self.assertRegex(out, r"n \(superci runs\)\s+11\b")
        self.assertNotIn("wall p50", out.split("criteria", 1)[1], "no pooled p50 row in a split")

    def test_the_pooled_p50_of_this_window_was_over_blacksmith_s_which_is_what_rolled_it_back(self):
        rest, records, since, now = load_split_fixture()
        b = [o for o in (G.is_obs(j, {}) for rid, br, c, js in rest for j in js if G.fleet_or_label(j) == "blacksmith") if o]
        s = [o for o in (G.is_obs(G.synth_job(e), {}) for e in records) if o]
        self.assertEqual((len(s), len({o.run_id for o in s})), (128, 11))
        self.assertEqual(T.q(G.wall_sample(b, 165.0), 50), 57.0)
        self.assertGreater(T.q(G.wall_sample(s, 165.0), 50), 57.0, "superci's pooled p50 over Blacksmith's: the old row failed any excess")

    def test_most_of_the_shards_are_paired_and_the_detail_names_the_worst(self):
        code, out = self.replay()
        detail = [l.strip() for l in out.splitlines() if l.strip().startswith("unit-tests (") and "/ Blacksmith" in l]
        self.assertEqual(len(detail), 20, "the median row's ten worst shards and the queue + wall row's ten (the tail row had no shard with legs enough)")
        self.assertRegex(detail[0], r"unit-tests \(25, 8\):.* = 1\.9\d\dx$")


class RecordsWallNotGitHubs(unittest.TestCase):
    """A superci leg the identity plane dispatched is `started` at GitHub when its identity accepts it, before the machine is found: GitHub's
    started to completed holds the wait for the machine. Superci's wall in a split is the listener record's wall_ms."""

    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp = SplitWindow.setUp
    run_gate = SplitWindow.run_gate
    line = SplitWindow.line
    WAIT = 30.0

    def window(self, wall_of_superci=60.0):
        runs, records = [], []
        shards = range(1, 11)
        for r in range(SHARD_RUNS):
            sup = []
            for i in shards:
                queued = NOW - 3000 + 40
                rec = dispatched(record(f"j{r}-{i}", 2.0, wall_of_superci + (r * 3) % 7, name=f"unit-tests ({i}, superci-8cpu, 8)", run=100 + r, queued_at=queued, branch="pr"), identity="superci-id-8cpu-0001")
                records.append(rec)
                created = queued - self.WAIT
                j = gh_job(7000 + r * 100 + i, 100 + r, 1, "success", created, created + 1, T.ts(rec["finish_time"]) + 1, fleet="superci", name=rec["name"], sha=f"s{r}", branch="pr")
                j.update(runner_name="superci-id-8cpu-0001", steps=[])
                sup.append(j)
            runs.append((100 + r, "pr", "success", sup))
            bs = []
            for i in shards:
                at = NOW - 3000
                j = gh_job(8000 + r * 100 + i, 200 + r, 1, "success", at, at + 2, at + 2 + 60.0 + (r * 3) % 7, fleet="blacksmith", name=f"unit-tests ({i}, blacksmith-8vcpu-ubuntu-2404, 8)", sha=f"b{r}", branch="pr")
                j["steps"] = []
                bs.append(j)
            runs.append((200 + r, "pr", "success", bs))
        return runs, records

    def test_a_dispatched_legs_wall_is_the_records_so_equal_halves_keep(self):
        runs, records = self.window()
        for rid, branch, conclusion, jobs in runs[::2]:
            leg = jobs[0]
            github_wall = T.ts(leg["completed_at"]) - T.ts(leg["started_at"])
            self.assertGreater(github_wall, 60.0 + self.WAIT - 2, "GitHub's started to completed holds the wait for a machine")
        code, out = self.run_gate(runs, records=records)
        self.assertRegex(self.line(out, "  PASS  wall (per shard)"), r"geometric mean 1\.000x over 10 shards")

    def test_the_same_window_read_from_github_takes_the_records_wall_for_the_legs_it_matches(self):
        runs, records = self.window()
        code, out = self.run_gate(runs, records=records, extra=["--superci-source", "github"])
        self.assertRegex(self.line(out, "  PASS  wall (per shard)"), r"geometric mean 1\.000x over 10 shards", "the queue rows fail on the wait, as they should; the wall row does not")
        self.assertRegex(out, r"superci's from the listener's job.record wall_ms, matched to (\d+) of \1 of GitHub's superci jobs")

    def test_a_github_read_with_no_record_in_the_window_says_that_its_superci_wall_holds_the_wait(self):
        runs, _ = self.window()
        code, out = self.run_gate(runs, records=None)
        self.assertIn("includes a dispatched job's wait for a machine", out)
        self.assertRegex(self.line(out, "  NOISE wall (per shard)") or self.line(out, "  FAIL  wall (per shard)"), r"geometric mean 1\.5\d\dx", "the wait is in the wall it reads")


# Ramp readiness (RAMP_ROW): unit-tests@50 goes to full only when each machine size on superci's half has been judged, on the median and on the tail, and not
# failed either. The row is report-only: it is in no ROLLBACK_ROWS, and a split's canary line carries it.
RAMP = "ramp readiness"
E2E, E2E_TAIL = "queue + wall (per shard)", "queue + wall tail (per shard)"


def slowed(S, cpus, factor):
    """S with the wall of every leg of the `cpus` size multiplied by `factor`."""
    return [dataclasses.replace(o, wall=o.wall * factor) if f"superci-{cpus}cpu" in o.name else o for o in S]


def thin_tail(B, cpus, keep, runs=5):
    """B with, for every shard of the `cpus` size not in `keep` (shard numbers), only the legs of its first `runs` runs: the median of those shards is still
    paired, but their p90 is of too few legs (MIN_TAIL_LEGS) for the tail row to take them."""
    first = min(o.run_id for o in B)
    def wanted(o):
        if f"blacksmith-{cpus}vcpu" not in o.name:
            return True
        shard = int(o.name.split("(")[1].split(",")[0])
        return shard in keep or o.run_id < first + runs
    return [o for o in B if wanted(o)]


class RampReadiness(unittest.TestCase):
    def rows(self, S, B):
        return rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True))

    def test_both_sizes_judged_and_passing_on_both_rows_are_ready(self):
        rows = self.rows(*simulated_halves(3, 24))
        self.assertEqual((rows[E2E].status, rows[E2E_TAIL].status), (G.PASS, G.PASS), "the window itself passes both rows")
        r = want(rows, RAMP)
        self.assertEqual((r.status, r.note), (G.PASS, ""))
        self.assertEqual(r.value, "4cpu: queue + wall PASS, queue + wall tail PASS; 8cpu: queue + wall PASS, queue + wall tail PASS")

    def test_the_row_is_report_only(self):
        self.assertNotIn(RAMP, G.ROLLBACK_ROWS)
        S, B = simulated_halves(3, 24)
        rows = G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)
        self.assertIn(RAMP, [r.name for r in rows])
        self.assertEqual(G.canary_verdict([dataclasses.replace(r, status=G.FAIL) if r.name == RAMP else r for r in rows], {}), [], "a FAIL of the row rolls nothing back")

    def test_a_size_with_three_tail_shards_of_eight_is_not_ready_on_its_tail(self):
        S, B = simulated_halves(3, 24)
        B = thin_tail(B, 4, keep={1, 2, 3})
        rows = self.rows(S, B)
        self.assertEqual(rows[E2E_TAIL].status, G.PASS, "the tail row judges 8cpu and does not fail 4cpu: it is not judged")
        self.assertEqual(rows[E2E].status, G.PASS)
        r = want(rows, RAMP)
        self.assertEqual(r.status, G.NOISE)
        self.assertEqual(r.note, f"not ready: 4cpu queue + wall tail not judged (3 of {G.MIN_PAIRED_SHARDS} shards with {G.MIN_TAIL_LEGS} legs a half); 8cpu ready")
        self.assertEqual(r.value, "4cpu: queue + wall PASS, queue + wall tail not judged; 8cpu: queue + wall PASS, queue + wall tail PASS")
        self.assertEqual(G.canary_verdict(list(rows.values()), {}), [], "no rollback")

    def test_the_canary_line_says_ready_or_not_ready(self):
        self.assertTrue(hasattr(G, "canary_line"))
        S, B = simulated_halves(3, 24)
        ready = self.rows(S, B)
        line = G.canary_line("unit-tests", 50, [], [], [], list(ready.values()))
        self.assertEqual(line, "canary unit-tests@50: KEEP   [ramp: ready]")
        thin = self.rows(S, thin_tail(B, 4, keep={1, 2, 3}))
        line = G.canary_line("unit-tests", 50, [], [], [], list(thin.values()))
        self.assertEqual(line, f"canary unit-tests@50: KEEP   [ramp: not ready: 4cpu queue + wall tail not judged (3 of {G.MIN_PAIRED_SHARDS} shards with {G.MIN_TAIL_LEGS} legs a half); 8cpu ready]")
        self.assertRegex(line, r"^canary ", "canary.sh's grep")
        self.assertEqual(G.canary_line("unit-tests", 50, ["x"], ["a"], ["b"], list(ready.values())),
                         "canary unit-tests@50: ROLL BACK (x)   [paging, no rollback: ['a']]   [split, no rollback: b]   [ramp: ready]")

    def test_a_size_that_fails_the_queue_plus_wall_row_is_named_and_the_canary_still_rolls_back_through_it(self):
        S, B = simulated_halves(3, 24)
        rows = self.rows(slowed(S, 4, 1.3), B)
        self.assertEqual((rows[E2E].status, rows[G.SHARD_ROW].status), (G.FAIL, G.FAIL))
        r = want(rows, RAMP)
        self.assertEqual(r.status, G.NOISE)
        self.assertRegex(r.note, r"^not ready: 4cpu queue \+ wall FAIL")
        self.assertIn("8cpu ready", r.note)
        self.assertRegex(r.value, r"^4cpu: queue \+ wall FAIL, queue \+ wall tail \w+.*; 8cpu: queue \+ wall PASS, queue \+ wall tail PASS$")
        reasons = G.canary_verdict(list(rows.values()), {})
        self.assertTrue(any(x.startswith(E2E) for x in reasons), reasons)
        self.assertFalse(any(x.startswith(G.SHARD_ROW) for x in reasons), "the wall row reports")
        self.assertFalse(any(RAMP in x for x in reasons))

    def test_a_size_that_fails_only_the_report_only_wall_rows_is_still_ready(self):
        # superci's wall +8% on every leg, its queue 2 s shorter than Blacksmith's... 60 s legs: 1.08 x 60 = 64.8 s against 60: the wall row's 5% margin is passed
        # over, the queue + wall row's 10% is not
        S, B = simulated_halves(3, 24)
        rows = self.rows(slowed(S, 4, 1.08), B)
        self.assertEqual((rows[G.SHARD_ROW].status, rows[E2E].status), (G.FAIL, G.PASS), (rows[G.SHARD_ROW].value, rows[E2E].value))
        self.assertEqual((want(rows, RAMP).status, want(rows, RAMP).note), (G.PASS, ""))

    def test_a_split_without_enough_runs_a_half_is_not_ready_on_either_row(self):
        rows = self.rows(*simulated_halves(3, 8))
        r = want(rows, RAMP)
        self.assertEqual(r.status, G.NOISE)
        self.assertRegex(r.note, r"4cpu queue \+ wall not judged .*; 8cpu queue \+ wall not judged")

    def test_a_job_that_is_not_split_has_no_ramp_row_and_its_rows_are_as_they_were(self):
        S = [obs(60.0 + i % 3, run=i, fleet="superci") for i in range(12)]
        B = [obs(60.0 + i % 3, run=100 + i, fleet="blacksmith") for i in range(30)]
        rows = G.evaluate_job(S, B, 165.0, [0.5] * 10)
        self.assertNotIn(RAMP, [r.name for r in rows])
        self.assertEqual([r.name for r in rows], ["n (superci runs)", "wall p50", "wall p90", "queue wait p50", "queue wait p90", "failures (superci)", "unexplained p50 (timeline)"])
        self.assertFalse(any("sizes" in repr(r) for r in rows), "a Row prints as it did")


class RampOnTheRealWindow(unittest.TestCase):
    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp = SplitWindow.setUp
    run_gate = SplitWindow.run_gate
    line = SplitWindow.line
    leg, run_of, runs = SplitWindow.leg, SplitWindow.run_of, SplitWindow.runs

    def test_the_09_24z_window_is_not_ready_and_names_the_rows_that_were_not_judged(self):
        rest, records, since, now = load_split_fixture()
        code, out = self.run_gate(rest, records=records, now=now, extra=["--since", since])
        self.assertEqual(code, G.KEEP, out)
        row = self.line(out, "  NOISE ramp readiness")
        self.assertTrue(row, out)
        self.assertRegex(row, r"4cpu: queue \+ wall \w+.*8cpu: queue \+ wall", row)
        self.assertRegex(row, r"not ready: .*queue \+ wall (tail )?not judged", row)
        canary = self.line(out, "canary ")
        self.assertTrue(canary.startswith("canary unit-tests@50: KEEP"), canary)
        self.assertRegex(canary, r"\[ramp: not ready: .*queue \+ wall (tail )?not judged.*\]$")

    def test_a_job_that_is_not_split_prints_no_ramp_row(self):
        runs = self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200)
        code, out = self.run_gate(runs, split=None)
        self.assertNotIn("ramp", out)


# The failures row is judged per machine size too, and a size is ready to ramp only when its own failures pass and it has MIN_RUNS_PER_SIZE superci runs
# (Nov 29: unit-tests was promoted on a pooled failures row that passed with 2 of 48 runs failed against Blacksmith's 8.6%, and its first 3 main runs on superci-4cpu went red).
def uneven_halves(seed, s_runs, s_queue, b_runs, b_queue):
    """(S, B) like size_mix_halves, but of different sizes: `s_runs` superci runs of which `s_queue` queue copies (24 4cpu legs each), `b_runs` Blacksmith runs of which
    `b_queue` (main pushes always run on Blacksmith, so its half has more 4cpu runs). Each run has a sha of its own, so a failure is excused only by a failed run of the same one."""
    rnd = random.Random(seed)
    shard = {(f, i, last): rnd.lognormvariate(0, 0.03) for f in ("superci", "blacksmith") for i in range(1, 29) for last in (1, 4, 8)}
    halves = []
    for fleet_name, n, q, first in (("superci", s_runs, s_queue, 1000), ("blacksmith", b_runs, b_queue, 5000)):
        half = [dataclasses.replace(o, sha=f"s{o.run_id}") for o in size_mix_half(rnd, fleet_name, n, q, 1.0, 1.0, first)]
        halves.append([dataclasses.replace(o, wall=o.wall * shard[(fleet_name, int(o.name.split("(")[1].split(",")[0]), int(o.name.rstrip(")").split(", ")[-1]))]) for o in half])
    return halves[0], halves[1]


def failing(obs, runs, size=None):
    """obs with the legs of `runs` (of `size` only, when given) failed."""
    return [dataclasses.replace(o, ok=False) if o.run_id in runs and (size is None or G.shard_size(o.name) == size) else o for o in obs]


FAILURES = "failures (superci)"


class FailuresPerSize(unittest.TestCase):
    """The shape of the Nov 29 unit-tests check: 4cpu legs run on main pushes and merge-queue copies alone (14 superci runs have them, 52 Blacksmith runs: main always runs
    on Blacksmith), 8cpu legs on every run. Superci's 4cpu legs fail in 3 runs, Blacksmith's 8cpu legs in 5 runs (8.3%): pooled, superci's 3 of 60 runs pass."""

    def window(self):
        S, B = uneven_halves(0, 60, 14, 70, 52)
        return failing(S, {1000, 1001, 1002}, "4cpu"), failing(B, {5055, 5057, 5059, 5061, 5063})

    def rows(self, S, B):
        return rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True))

    def sizes(self, rows):
        got = want(rows, FAILURES).sizes
        self.assertTrue(got, "the failures row of a split holds a reading of each size")
        return {x.size: x for x in got}

    def test_a_size_that_fails_alone_is_not_ready_though_the_pooled_failures_row_passes(self):
        rows = self.rows(*self.window())
        self.assertEqual(want(rows, FAILURES).status, G.PASS, "pooled: 3 of 60 superci runs against 5 of 70 on Blacksmith")
        self.assertEqual((rows[E2E].status, rows[E2E_TAIL].status), (G.PASS, G.PASS), "the wall rows judge both sizes and pass them")
        ramp = want(rows, RAMP)
        self.assertEqual((ramp.status, ramp.note), (G.NOISE, "not ready: 4cpu failures FAIL (3 of 14 superci runs failed against Blacksmith's 0 of 52; Fisher p 0.00795); 8cpu ready"))
        self.assertEqual(ramp.value, "4cpu: queue + wall PASS, queue + wall tail PASS, failures FAIL; 8cpu: queue + wall PASS, queue + wall tail PASS", "a size whose failures pass adds nothing")
        self.assertEqual(G.canary_verdict(list(rows.values()), {}), [], "not ready is no rollback")
        self.assertEqual(G.canary_line("unit-tests", 50, [], [], [], list(rows.values())),
                         "canary unit-tests@50: KEEP   [ramp: not ready: 4cpu failures FAIL (3 of 14 superci runs failed against Blacksmith's 0 of 52; Fisher p 0.00795); 8cpu ready]")

    def test_the_same_window_without_the_4cpu_failures_is_ready_and_its_sizes_say_so(self):
        S, B = self.window()
        S = [dataclasses.replace(o, ok=True) for o in S]
        rows = self.rows(S, B)
        self.assertEqual((want(rows, RAMP).status, want(rows, RAMP).note), (G.PASS, ""))
        sizes = self.sizes(rows)
        self.assertEqual(sorted(sizes), ["4cpu", "8cpu"])
        self.assertEqual((sizes["4cpu"].s_runs, sizes["4cpu"].s_failed, sizes["4cpu"].b_runs, sizes["4cpu"].short, sizes["4cpu"].ok), (14, 0, 52, False, True))
        self.assertEqual((sizes["8cpu"].s_runs, sizes["8cpu"].b_runs, sizes["8cpu"].b_failed, sizes["8cpu"].b_counted), (60, 70, 5, 5))

    def test_each_size_counts_its_runs_failed_runs_and_counted_runs_on_both_fleets(self):
        rows = self.rows(*self.window())
        sizes = self.sizes(rows)
        four, eight = sizes["4cpu"], sizes["8cpu"]
        self.assertEqual((four.s_runs, four.s_failed, four.s_counted, four.b_runs, four.b_failed, four.b_counted), (14, 3, 3, 52, 0, 0))
        self.assertEqual((eight.s_runs, eight.s_failed, eight.s_counted, eight.b_runs, eight.b_failed, eight.b_counted), (60, 0, 0, 70, 5, 5))
        self.assertFalse(four.ok)
        self.assertTrue(eight.ok)

    def test_a_failure_blacksmith_shares_on_the_same_commit_is_excused_at_its_size_as_pooled(self):
        S, B = self.window()
        # Blacksmith's main push of the same commits failed too: a superci failure on a commit Blacksmith failed is no superci fault
        B = [dataclasses.replace(o, sha=f"s{1000 + i % 3}", ok=False) if o.run_id in (5000, 5001, 5002) and G.shard_size(o.name) == "4cpu" else o
             for i, o in enumerate(B)]
        sizes = self.sizes(self.rows(S, B))
        self.assertEqual((sizes["4cpu"].s_failed, sizes["4cpu"].s_counted), (3, 0), "3 failed runs, none left after the excusal")
        self.assertTrue(sizes["4cpu"].ok)

    def test_a_size_with_few_blacksmith_runs_is_held_to_the_floor_of_one_failed_run(self):
        S, B = uneven_halves(0, 60, 14, 70, 3)  # Blacksmith has 3 runs with 4cpu legs, under MIN_RUNS
        S = failing(S, {1000, 1001}, "4cpu")
        sizes = self.sizes(self.rows(S, B))
        self.assertEqual((sizes["4cpu"].b_runs, sizes["4cpu"].p, sizes["4cpu"].ok), (3, None, False), "2 failed runs against a baseline too small to know a rate: over the 1 the floor allows")
        self.assertRegex(sizes["4cpu"].problem, r"Blacksmith has 3 runs of it, so at most 1 may fail")

    def test_a_size_with_under_the_floor_of_superci_runs_is_not_ready_whatever_its_failures(self):
        full = size_mix_halves(0, 48, 24)
        self.assertEqual(want(self.rows(*full), RAMP).status, G.PASS, "24 runs a half carry 4cpu legs: ready as the wall rows judge them")
        with mock.patch.object(G, "MIN_RUNS_PER_SIZE", 25, create=True):
            rows = self.rows(*full)
        ramp = want(rows, RAMP)
        self.assertEqual(ramp.status, G.NOISE, ramp.value)
        self.assertEqual(ramp.note, "not ready: 4cpu failures not judged (24 superci runs with its legs, under 25); 8cpu ready")
        self.assertEqual(G.canary_verdict(list(rows.values()), {}), [], "short of runs is no rollback")

    def test_the_floor_is_ten_runs_like_the_wall_rows(self):
        self.assertEqual(getattr(G, "MIN_RUNS_PER_SIZE", None), G.MIN_SHARD_RUNS)
        S, B = size_mix_halves(0, 12, 4)
        sizes = self.sizes(self.rows(S, B))
        self.assertEqual((sizes["4cpu"].s_runs, sizes["4cpu"].short), (4, True))
        self.assertEqual((sizes["8cpu"].s_runs, sizes["8cpu"].short), (12, False))

    def test_a_job_that_is_not_split_has_no_sizes_and_its_failures_row_is_as_it_was(self):
        S = [obs(60.0 + i % 3, run=i, fleet="superci") for i in range(12)]
        B = [obs(60.0 + i % 3, run=100 + i, fleet="blacksmith") for i in range(30)]
        row = want(rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10)), FAILURES)
        self.assertEqual(row.sizes, ())


class SizesOnTheGatesOutput(unittest.TestCase):
    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp = SplitWindow.setUp
    run_gate = SplitWindow.run_gate
    line = SplitWindow.line
    leg, run_of, runs = SplitWindow.leg, SplitWindow.run_of, SplitWindow.runs

    def test_a_split_check_prints_each_sizes_runs_failed_runs_and_counted_runs_as_one_json_line(self):
        rest, records, since, now = load_split_fixture()
        code, out = self.run_gate(rest, records=records, now=now, extra=["--since", since])
        lines = [l for l in out.splitlines() if l.startswith("sizes-json ")]
        self.assertEqual(len(lines), 1, out)
        got = json.loads(lines[0].split(" ", 1)[1])
        self.assertEqual((got["v"], got["min_runs_per_size"]), (1, G.MIN_RUNS_PER_SIZE))
        self.assertTrue(got["sizes"], got)
        for size, d in got["sizes"].items():
            self.assertRegex(size, r"^\d+cpu$")
            self.assertEqual(sorted(d), ["blacksmith", "ok", "p", "short", "superci"])
            for half in ("superci", "blacksmith"):
                self.assertEqual(sorted(d[half]), ["counted", "failed", "runs"])
                self.assertTrue(d[half]["runs"] >= d[half]["failed"] >= d[half]["counted"] >= 0, d)
        self.assertFalse(got["ramp"]["ready"], "the 09:24Z window is not ready")
        verdict = [l for l in out.splitlines() if l.startswith("canary ")]
        self.assertEqual(len(verdict), 1, "canary.sh's grep still finds one verdict line")

    def test_a_job_that_is_not_split_prints_no_sizes_line(self):
        runs = self.runs("superci", 6, 100) + self.runs("blacksmith", 6, 200)
        code, out = self.run_gate(runs, split=None)
        self.assertNotIn("sizes-json", out)


class RawLogReader(unittest.TestCase):
    """A job's log is read over REST with the App's token (GET /repos/{o}/{r}/actions/jobs/{id}/logs answers 302 to the raw log), never through gh, whose output parser
    refuses a log that holds escape sequences (`gh api actions/jobs/<id>/logs: the response contains terminal escape sequences; pass --allow-escape-sequences`, after a gh CLI change)."""
    JOB = {"id": 7, "name": "unit-tests", "completed_at": "2026-12-01T11:00:00Z", "steps": []}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.seen, self.status, self.blob = [], 302, ""
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(h):
                test.seen.append((h.path, h.headers.get("Authorization")))
                if h.path == "/repos/o/r/actions/jobs/7/logs" and test.status == 302:
                    h.send_response(302)
                    h.send_header("Location", f"http://127.0.0.1:{h.server.server_port}/blob/7")
                    h.end_headers()
                elif h.path == "/blob/7":
                    body = test.blob.encode()
                    h.send_response(200)
                    h.send_header("Content-Length", str(len(body)))
                    h.end_headers()
                    h.wfile.write(body)
                else:
                    h.send_response(test.status if test.status != 302 else 404)
                    h.end_headers()

            def log_message(h, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        empty = os.path.join(self.tmp, "nobin")
        os.makedirs(empty)
        patches = [mock.patch.dict(os.environ, PATH=empty, SUPERCI_GITHUB_API=f"http://127.0.0.1:{srv.server_port}", SUPERCI_TEST="1", SUPERCI_APP_TOKEN_CMD=TOKEN_OK),
                   mock.patch.object(G.T.AUTH, "_tokens", {}), mock.patch.object(G.T.AUTH, "personal", False)]
        for m in patches:
            m.start()
            self.addCleanup(m.stop)
        self.assertIsNone(shutil.which("gh"), "no gh CLI on this PATH")

    def reader(self):
        gh = G.T.GitHub("o/r", G.T.Cache(os.path.join(self.tmp, "gh")))
        return gh, G.NameReader(gh, G.T.Cache(os.path.join(self.tmp, "names")), G.NAME_SOURCES["unit-tests"])

    def read(self, reader):
        try:
            return reader.read(self.JOB)
        except Exception as e:  # what the caller would have seen: reported as the value, so a failure is an assertion on it
            return f"{type(e).__name__}: {e}"

    def test_failing_tests_are_read_from_a_log_with_escape_sequences_and_no_gh(self):
        lines = unit_log("suite > stampDoubles").splitlines()
        # colours, a cursor hide, a window title (OSC) and a charset switch around the lines bun and the runner print
        noise = "\x1b]0;bun test\x07\x1b(B\x1b[?25l"
        self.blob = "\r\n".join(l.replace(STAMP, STAMP + noise, 1).replace("(fail)", "\x1b[31m(fail)\x1b[0m") for l in lines) + "\r\n"
        gh, reader = self.reader()
        got = self.read(reader)
        self.assertIsInstance(got, G.Read, got)
        self.assertEqual((got.tests, got.coarse, got.hard), (frozenset({"src/a.test.ts :: suite > stampDoubles"}), frozenset(), ()), got)
        self.assertEqual(gh.calls, 1, "one REST read for the log: the redirect to the log store is not a read of the API")

    def test_the_token_goes_to_the_api_and_not_to_the_log_store(self):
        self.blob = unit_log("a > b")
        gh, reader = self.reader()
        self.read(reader)
        self.assertEqual(self.seen, [("/repos/o/r/actions/jobs/7/logs", f"Bearer {APP_TOKEN}"), ("/blob/7", None)])

    def test_a_log_read_that_fails_is_unread_and_not_retried_on_a_refusal(self):
        self.status = 404  # logs expired
        gh, reader = self.reader()
        got = self.read(reader)
        self.assertIsInstance(got, G.Read, got)
        self.assertEqual(got.tests, frozenset())
        self.assertRegex(got.why, r"^log not read \(.*404", "fail-closed: the failure counts and cannot be excused")
        self.assertEqual(len(self.seen), 1, "a 404 is not tried again")

    def test_a_log_that_is_not_utf8_is_unread_as_before(self):
        gh, reader = self.reader()
        with mock.patch.object(gh, "api", side_effect=lambda *a, **k: b"\xff\xfe".decode("utf-8")):
            got = self.read(reader)
        self.assertRegex(got.why, r"^log not read \(it is not valid UTF-8")


# The wall rows print the p of each size. permutation_p stops drawing once p > alpha is certain, so a PASS's p is an estimate from fewer draws: the text says so
# instead of printing it as the p of every draw. A FAIL has every draw and prints its p.
class EarlyStoppedPText(unittest.TestCase):
    def test_a_pass_that_stopped_early_says_so_and_prints_no_bare_p(self):
        S, B = simulated_halves(3, 24)
        for row in (G.shard_wall_row(S, B, 165.0), G.tail_row(S, B, 165.0)):
            self.assertEqual(row.status, G.PASS)
            self.assertNotRegex(row.value, r"p = ", row.value)
            self.assertRegex(row.value, rf"p > 0\.005, stopped at \d+ of {G.PERMUTATIONS} draws\)", row.value)
            self.assertEqual(len(re.findall(r"stopped at", row.value)), 2, "one for each size")

    def test_a_fail_prints_its_full_draw_p_and_a_passing_size_beside_it_prints_the_stop(self):
        S, B = simulated_halves(3, 24)
        for build in (G.shard_wall_row, G.tail_row):
            row = build(slowed(S, 4, 1.3), B, 165.0)
            self.assertEqual(row.status, G.FAIL, row.value)
            four, eight = row.value.split("8cpu")[0], row.value.split("8cpu")[1]
            self.assertRegex(four, r"4cpu .*\(p = [\d.e-]+\)", row.value)
            self.assertNotIn("stopped", four, "a FAIL has every draw")
            self.assertRegex(eight, r"stopped at \d+ of 2000 draws", row.value)

    def test_the_p_of_the_draws_is_the_same_number_it_was(self):
        S, B = run_halves([1.2 + 0.01 * i for i in range(10)], [1.0 + 0.01 * i for i in range(10)])
        full = G.permutation_p(S, B, 165.0, keys_of(S), G.WALL_MARGIN, 50, 0.005, "x", stop_early=False)
        self.assertEqual(G.permutation_p(S, B, 165.0, keys_of(S), G.WALL_MARGIN, 50, 0.005, "x"), full, "the verdict side of the test is untouched")
        self.assertEqual(getattr(full, "draws", None), G.PERMUTATIONS)


# A split wall row judges a size only when each half has MIN_SHARD_RUNS runs with legs of that size. megpt-mono's unit plan gives 4cpu legs to merge-queue copies
# and non-PR runs alone (24 legs, shards 1 to 24, about 100 s, and 1 or 2 8cpu legs of their own); a PR run has 28 legs, all 8cpu (about 55 s).
def size_mix_half(rnd, fleet, n_runs, queue_runs, f4=1.0, f8=1.0, first=1000, run_sigma=0.04, leg_sigma=0.08):
    """One half of a window of unit-tests runs: `queue_runs` queue copies and the rest PR runs. `f4` and `f8` scale superci's legs of a size."""
    out, jid = [], 0
    for r in range(n_runs):
        queue = r < queue_runs
        run_factor = rnd.lognormvariate(0, run_sigma)
        legs = [(i, 4, 100.0) for i in range(1, 25)] + [(i, 1, 55.0) for i in (25, 26)[: rnd.choice((1, 2))]] if queue else [(i, 8, 55.0) for i in range(1, 29)]
        for i, last, base in legs:
            cpus = 4 if last == 4 else 8
            label = f"superci-{cpus}cpu" if fleet == "superci" else f"blacksmith-{cpus}vcpu-ubuntu-2404"
            wall = base * ((f4 if cpus == 4 else f8) if fleet == "superci" else 1.0) * run_factor * rnd.lognormvariate(0, leg_sigma)
            jid += 1
            out.append(G.Obs(first * 100000 + jid, first + r, "", "", fleet, True, 1.0, round(wall), name=f"unit-tests ({i}, {label}, {last})"))
    return out


def size_mix_halves(seed, n_runs, queue_runs, r4=1.0, r8=1.0):
    """(S, B) of `n_runs` runs a half with `queue_runs` queue copies each, a fixed spread of 3% over the shards on each fleet."""
    rnd = random.Random(seed)
    shard = {(f, i, last): rnd.lognormvariate(0, 0.03) for f in ("superci", "blacksmith") for i in range(1, 29) for last in (1, 4, 8)}
    halves = []
    for fleet, f4, f8, first in (("superci", r4, r8, 1000), ("blacksmith", 1.0, 1.0, 2000)):
        half = size_mix_half(rnd, fleet, n_runs, queue_runs, f4, f8, first)
        halves.append([dataclasses.replace(o, wall=o.wall * shard[(fleet, int(o.name.split("(")[1].split(",")[0]), int(o.name.rstrip(")").split(", ")[-1]))]) for o in half])
    return halves[0], halves[1]


def size_state(row, size):
    return next(x for x in row.sizes if x.size == size)


def with_reruns(obs, size="4cpu", attempts=3):
    """`obs` with every leg of `size` run `attempts` times (the same run, new attempts a little slower): a shard with 10 legs from fewer runs."""
    extra = [dataclasses.replace(o, job_id=o.job_id + 10_000_000 * k, attempt=k + 1, wall=o.wall * (1 + 0.02 * k)) for o in obs if G.shard_size(o.name) == size for k in range(1, attempts)]
    return obs + extra


class SizeRunFloor(unittest.TestCase):
    def rows(self, S, B):
        return rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True))

    def test_twelve_runs_a_half_with_four_queue_copies_judge_8cpu_and_not_4cpu_and_are_not_ready_to_ramp(self):
        rows = self.rows(*size_mix_halves(0, 12, 4))
        row = want(rows, G.SHARD_ROW)
        self.assertFalse(size_state(row, "4cpu").judged, f"4 and 4 runs have 4cpu legs, a least p of 1/70 over the alpha: it cannot FAIL, so it is not judged ({row.value})")
        self.assertEqual(size_state(row, "4cpu").short_runs, (4, 4, G.MIN_SHARD_RUNS))
        self.assertTrue(size_state(row, "8cpu").judged, f"the 8 PR runs and the queue copies' 8cpu legs make 12 and 12 runs ({row.value})")
        self.assertEqual(row.status, G.PASS, f"the judged size passes; the row is not NOISE ({row.note})")
        self.assertRegex(row.value, r"4cpu \d\.\d{3}x over 24 \(4 and 4 runs with 4cpu legs, under 10 a half: not judged\)", row.value)
        self.assertRegex(row.value, r"8cpu \d\.\d{3}x over \d+ \(p ", row.value)
        self.assertNotIn("(p ", row.value.split(", 8cpu")[0], "no p for a size that is not judged")
        ramp = want(rows, RAMP)
        self.assertEqual(ramp.status, G.NOISE, ramp.note)
        self.assertIn("4cpu queue + wall not judged (4 superci and 4 Blacksmith runs with 4cpu legs, under 10 a half)", ramp.note)
        self.assertRegex(ramp.value, r"^4cpu: queue \+ wall not judged, queue \+ wall tail not judged; 8cpu: queue \+ wall PASS, queue \+ wall tail ")
        self.assertEqual(G.canary_verdict(list(rows.values()), {}), [], "no rollback")

    def test_the_readiness_row_names_the_short_size_and_how_many_runs_each_half_has_on_both_rows(self):
        # 14 runs a half, 4 of them queue copies, the 4cpu legs run 3 times so that their shards have the 10 legs the tail row needs: the median row and the tail
        # row both see 4cpu in 4 runs a half, and 8cpu (the 10 PR runs, 10 legs a shard) judged on both.
        S, B = (with_reruns(h) for h in size_mix_halves(0, 14, 4))
        rows = self.rows(S, B)
        for name in (G.SHARD_ROW, G.TAIL_ROW, E2E, E2E_TAIL):
            self.assertEqual(size_state(rows[name], "4cpu").short_runs, (4, 4, G.MIN_SHARD_RUNS), name)
            self.assertTrue(size_state(rows[name], "8cpu").judged, name)
        ramp = want(rows, RAMP)
        self.assertEqual(ramp.status, G.NOISE)
        self.assertEqual(ramp.value, "4cpu: queue + wall not judged, queue + wall tail not judged; 8cpu: queue + wall PASS, queue + wall tail PASS")
        self.assertEqual(ramp.note, "not ready: 4cpu queue + wall not judged (4 superci and 4 Blacksmith runs with 4cpu legs, under 10 a half), "
                                    "queue + wall tail not judged (4 superci and 4 Blacksmith runs with 4cpu legs, under 10 a half); 8cpu ready")

    def test_the_tail_row_has_the_same_floor_and_is_noise_when_no_size_has_the_runs(self):
        S, B = (with_reruns(h) for h in size_mix_halves(0, 12, 4))
        row = G.tail_row(S, B, 165.0)
        self.assertEqual(row.status, G.NOISE, f"12 legs a shard of 4 runs: the shards are enough, the runs are not ({row.value})")
        self.assertEqual(row.note, "not enough runs yet: no size has 10 runs a half with its legs (4cpu: 4 and 4)")
        self.assertEqual(G.canary_verdict([row], {}), [])

    def test_a_size_with_the_floor_of_runs_a_half_is_judged_and_one_run_under_it_is_not(self):
        # 12 runs a half, 4cpu legs in 9 or 10 of each half's runs (the others PR runs). Equal fleets: nothing fails, the question is what is judged.
        for queue_runs, judged in ((G.MIN_SHARD_RUNS - 1, False), (G.MIN_SHARD_RUNS, True)):
            row = G.shard_wall_row(*size_mix_halves(0, 12, queue_runs), 165.0)
            self.assertEqual(size_state(row, "4cpu").judged, judged, f"{queue_runs} runs a half with 4cpu legs: {row.value}")
            self.assertTrue(size_state(row, "8cpu").judged)

    def test_the_run_floor_is_the_runs_of_the_size_and_not_of_the_half(self):
        S, B = size_mix_halves(0, 12, 4)
        self.assertEqual((len({o.run_id for o in S}), len({o.run_id for o in B})), (12, 12), "the whole-half count is 12, over the floor of 10")
        self.assertFalse(size_state(G.shard_wall_row(S, B, 165.0), "4cpu").judged)

    def test_with_no_size_judged_the_median_row_is_noise_and_says_which_runs_are_short(self):
        S, B = size_mix_halves(0, 12, 4)
        S, B = ([o for o in h if not o.name.endswith(", 1)")] for h in (S, B))  # the queue copies' own 8cpu shards out: 8cpu is in the 8 PR runs alone
        row = G.shard_wall_row(S, B, 165.0)
        self.assertEqual(row.status, G.NOISE, row.value)
        self.assertEqual(row.note, "not enough runs yet: no size has 10 runs a half with its legs (4cpu: 4 and 4, 8cpu: 8 and 8)")
        self.assertEqual(G.canary_verdict([row], {}), [], "NOISE sends nothing back")

    def test_a_size_that_is_not_judged_cannot_fail_even_when_it_is_slow(self):
        # A guard, not a regression test: base could not FAIL 4cpu in 4 runs a half either (that was the defect, a row that could only PASS).
        S, B = size_mix_halves(0, 12, 4, r4=1.5)
        for build in (G.shard_wall_row, G.tail_row):
            self.assertNotEqual(build(S, B, 165.0).status, G.FAIL)


    def test_runs_whose_legs_of_the_size_all_failed_are_not_counted_toward_the_floor(self):
        # Review of #95: 24 runs a half, 10 queue copies each; in 9 of superci's 10 the 4cpu legs all fail, and the tenth's are 3x slower. The test has 1
        # superci run of 4cpu to exchange (11 assignments, a least p of 1/11): it cannot FAIL, so 4cpu must not be judged.
        S, B = size_mix_halves(0, 24, 10)
        queue = sorted({o.run_id for o in S if G.shard_size(o.name) == "4cpu"})
        failed, slow = set(queue[:9]), queue[9]
        S = [dataclasses.replace(o, ok=False) if o.run_id in failed and G.shard_size(o.name) == "4cpu"
             else dataclasses.replace(o, wall=o.wall * 3) if o.run_id == slow and G.shard_size(o.name) == "4cpu" else o for o in S]
        row = G.shard_wall_row(S, B, 165.0)
        self.assertFalse(size_state(row, "4cpu").judged, row.value)
        self.assertEqual(size_state(row, "4cpu").short_runs, (1, 10, G.MIN_SHARD_RUNS), row.value)
        self.assertTrue(size_state(row, "8cpu").judged, row.value)

    def test_a_leg_cancelled_after_it_started_is_a_wall_and_its_run_counts(self):
        # wall_sample counts a job cancelled after it started at the time it ran, so permutation_p exchanges its run: the floor counts it too.
        S, B = size_mix_halves(0, 12, G.MIN_SHARD_RUNS)
        S = [dataclasses.replace(o, ok=False, cancelled=True) if G.shard_size(o.name) == "4cpu" else o for o in S]
        self.assertEqual(G.size_runs(S, B, 165.0, {"4cpu": [(k,) for k in {G.shard_key(o.name) for o in S if G.shard_size(o.name) == "4cpu"}]})["4cpu"],
                         (G.MIN_SHARD_RUNS, G.MIN_SHARD_RUNS))

class SizeRunFloorMet(unittest.TestCase):
    """The floor met: guards (they pass without the floor too). 24 runs a half with 10 queue copies each judge 4cpu, and a real 4cpu +30% still rolls back."""
    QUEUE = 10

    def rows(self, S, B):
        return {r.name: r for r in G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)}

    def test_4cpu_is_judged_at_24_runs_a_half_with_ten_queue_copies_and_a_clean_window_is_ready(self):
        rows = self.rows(*size_mix_halves(0, 24, self.QUEUE))
        for name in (G.SHARD_ROW, G.TAIL_ROW):
            self.assertTrue(size_state(rows[name], "4cpu").judged, rows[name].value)
            self.assertTrue(size_state(rows[name], "8cpu").judged, rows[name].value)
            self.assertEqual(rows[name].status, G.PASS)
        self.assertEqual((rows[RAMP].status, rows[RAMP].note), (G.PASS, ""))

    def test_4cpu_plus_30_percent_with_8cpu_faster_rolls_back_in_at_least_98_of_100_windows(self):
        caught = 0
        for seed in range(100):
            S, B = size_mix_halves(seed, 24, self.QUEUE, r4=1.3, r8=0.905)
            wall, tail = G.shard_wall_row(S, B, 165.0), G.tail_row(S, B, 165.0)
            caught += wall.status == G.FAIL or tail.status == G.FAIL
        self.assertGreaterEqual(caught, 98, f"{caught} of 100")


# ---------------------------------------------------------------------------------------------------------------------
# A split's speed end to end (E2E_ROW). superci runs near-zero warm pools with a hibernated reserve that resumes in about 13 s: its queue alone reads worse than
# Blacksmith's, and queue + wall is what a job waits for. The row judges the per-shard median of queue + wall, superci's over Blacksmith's, against 1 + 10%, with the
# wall row's statistics; the two queue rows stay in the output and are report-only in a split.
# ---------------------------------------------------------------------------------------------------------------------

QUEUE_ROWS = ("queue wait p50", "queue wait p90")


def e2e_halves(runs, s_queue, s_wall_factor, b_queue=1.0, wall=100.0, shards=10, cpus=4):
    """(S, B): `shards` shards of one size, `runs` runs a half. Every leg of Blacksmith waits `b_queue` s and runs `wall` x the run's weight; superci's waits
    `s_queue` s and runs `s_wall_factor` times Blacksmith's wall."""
    s = [shard_job(1000 + r, i + 1, cpus, "superci", wall * s_wall_factor * rw(r), queue=s_queue) for r in range(runs) for i in range(shards)]
    b = [shard_job(2000 + r, i + 1, cpus, "blacksmith", wall * rw(r), queue=b_queue) for r in range(runs) for i in range(shards)]
    return split_obs(s), split_obs(b)


def reasons_of(reasons):
    return [r.split(":")[0] for r in reasons]


class QueuePlusWall(unittest.TestCase):
    def test_a_queue_13_s_slower_per_leg_with_a_wall_10_percent_faster_is_inside_the_margin_and_keeps(self):
        S, B = e2e_halves(20, s_queue=14.0, s_wall_factor=0.9)  # 14 + 90 = 104 s against 1 + 100 = 101 s: 1.03x
        rows, reasons = verdict_of(S, B)
        self.assertEqual(reasons, [], "the queue rows alone no longer send a split back (on 3730a3c: `queue wait p50` and `queue wait p90`)")
        r = want(rows, E2E)
        self.assertEqual(r.status, G.PASS, r)
        self.assertRegex(r.value, r"4cpu 1\.0[23]\dx over 10 \(")
        self.assertEqual(want(rows, E2E_TAIL).status, G.PASS)
        self.assertEqual((want(rows, G.SHARD_ROW).status, want(rows, G.TAIL_ROW).status), (G.PASS, G.PASS))
        for name in QUEUE_ROWS:
            self.assertEqual(want(rows, name).status, G.FAIL, f"{name} still reads and still fails: it is printed")
            self.assertIn("report-only in a split, no rollback", want(rows, name).note)
        self.assertNotIn("queue wait p90", "; ".join(reasons))
        self.assertEqual(reasons, [], "the queue rows alone no longer send a split back")
        rows_list = G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)
        self.assertEqual(G.canary_line("unit-tests", 50, G.canary_verdict(rows_list, {}), [], [], rows_list)[:27], "canary unit-tests@50: KEEP ")

    def test_a_wall_8_percent_slower_per_shard_with_the_queue_within_2_s_is_inside_10_percent_end_to_end_and_keeps_with_the_wall_rows_reported(self):
        # simulated_halves: superci's every wall x1.08, its queue 1.5 s against Blacksmith's 1 s: queue + wall is about 1.08x, inside the 10% margin; the wall row's own 5%
        # margin is passed, in 11 of the first 20 windows at 24 runs a half (the five first of them are asserted): on 3730a3c each of those rolled back on `wall (per shard)`.
        for seed in range(20):
            S, B = simulated_halves(seed, 24, regression=1.08)
            S = [dataclasses.replace(o, queue=1.5) for o in S]
            rows, reasons = verdict_of(S, B)
            self.assertEqual(reasons, [], (seed, reasons))
            for name in (E2E, E2E_TAIL):
                self.assertEqual(want(rows, name).status, G.PASS, (seed, name))
            if seed in (0, 1, 3, 5, 7):
                wall = want(rows, G.SHARD_ROW)
                self.assertEqual(wall.status, G.FAIL, (seed, wall.value))
                self.assertIn("report-only in a split, no rollback", wall.note)
                rows_list = G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)
                self.assertTrue(G.canary_line("unit-tests", 50, G.canary_verdict(rows_list, {}), [], [], rows_list).startswith("canary unit-tests@50: KEEP"))
        self.assertIn("report-only in a split", want(rows, G.TAIL_ROW).note)
        self.assertNotIn(G.SHARD_ROW, G.ROLLBACK_ROWS)
        self.assertNotIn(G.TAIL_ROW, G.ROLLBACK_ROWS)

    def test_a_split_15_percent_slower_end_to_end_rolls_back(self):
        for seed in range(20):
            S, B = simulated_halves(seed, 30, regression=1.15)
            S = [dataclasses.replace(o, queue=1.5) for o in S]
            rows, reasons = verdict_of(S, B)
            self.assertTrue(reasons and set(reasons_of(reasons)) <= {E2E, E2E_TAIL}, (seed, reasons, [(r.name, r.value) for r in rows.values() if r.name in (E2E, E2E_TAIL)]))
        self.assertTrue(G.canary_line("unit-tests", 50, reasons, [], [], G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)).startswith("canary unit-tests@50: ROLL BACK (queue + wall"))

    def test_the_ceiling_and_failures_rows_still_roll_a_split_back_and_a_job_that_is_not_split_is_unchanged(self):
        S, B = PerShardWall("test_a_split_has_one_wall_row_per_shard_and_no_pooled_wall_rows").halves(1.0, runs=20)
        rows, reasons = verdict_of(S, B, ceiling=59.0)
        self.assertEqual(reasons_of(reasons), ["wall p90 (ceiling)"])
        for name in ("wall p50", "wall p90", "failures (superci)", "wall p90 (ceiling)"):
            self.assertIn(name, G.ROLLBACK_ROWS)

    def test_the_queue_rows_are_in_the_rollback_rows_of_a_job_that_is_not_split_and_the_new_row_only_of_a_split(self):
        self.assertIn(E2E, G.ROLLBACK_ROWS)
        self.assertEqual(G.QUEUE_ROWS, QUEUE_ROWS)
        self.assertTrue(set(QUEUE_ROWS) <= set(G.ROLLBACK_ROWS), "a plain job still rolls back on its queue rows")
        S, B = e2e_halves(20, s_queue=14.0, s_wall_factor=0.9)
        rows = G.evaluate_job(S, B, 165.0, [0.5] * 10)  # not split: pooled rows, no new row
        self.assertNotIn(E2E, [r.name for r in rows])
        self.assertEqual(sorted(reasons_of(G.canary_verdict(rows, {}))), ["queue wait p50", "queue wait p90"])

    def test_a_split_that_is_20_percent_slower_overall_fails_the_new_row_and_rolls_back_on_it_alone(self):
        S, B = e2e_halves(20, s_queue=21.0, s_wall_factor=1.0)  # 21 + 100 = 121 s against 101 s: 1.20x, every wall the same
        rows, reasons = verdict_of(S, B)
        r = want(rows, E2E)
        self.assertEqual(r.status, G.FAIL, r)
        self.assertIn("superci's queue + wall is slower than chance allows on 4cpu", r.note)
        self.assertEqual((want(rows, G.SHARD_ROW).status, want(rows, G.TAIL_ROW).status), (G.PASS, G.PASS), "the machine is as fast")
        self.assertEqual(reasons_of(reasons), [E2E, E2E_TAIL], "the median and the tail of queue + wall are both 20% over: " + str(reasons))

    def test_the_row_is_judged_from_the_run_floor_as_the_wall_row_is(self):
        S, B = size_mix_halves(0, 12, 4, r4=1.0)
        S = [dataclasses.replace(o, queue=o.queue + 30.0) if G.shard_size(o.name) == "4cpu" else o for o in S]  # 4cpu: +30 s on 100 s: 1.3x, but in 4 runs a half
        rows = {r.name: r for r in G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)}
        row = want(rows, E2E)
        self.assertFalse(size_state(row, "4cpu").judged, row.value)
        self.assertEqual(size_state(row, "4cpu").short_runs, (4, 4, G.MIN_SHARD_RUNS))
        self.assertTrue(size_state(row, "8cpu").judged, row.value)
        self.assertEqual(row.status, G.PASS, "the judged size passes and the one short of runs cannot fail")
        self.assertRegex(row.value, r"4cpu \d\.\d{3}x over 24 \(4 and 4 runs with 4cpu legs, under 10 a half: not judged\)")
        self.assertEqual(G.canary_verdict(list(rows.values()), {}), [])

    def test_a_size_with_the_floor_of_runs_is_judged_and_fails_and_one_run_under_it_is_not_judged(self):
        for queue_runs, judged in ((G.MIN_SHARD_RUNS - 1, False), (G.MIN_SHARD_RUNS, True)):
            S, B = size_mix_halves(0, 24, queue_runs)
            S = [dataclasses.replace(o, queue=o.queue + 30.0) if G.shard_size(o.name) == "4cpu" else o for o in S]
            row = G.e2e_row(S, B, 165.0)
            self.assertEqual(size_state(row, "4cpu").judged, judged, f"{queue_runs} runs a half with 4cpu legs: {row.value}")
            self.assertEqual(row.status, G.FAIL if judged else G.PASS, row.value)

    def test_with_no_size_judged_the_row_is_noise_and_sends_nothing_back(self):
        S, B = size_mix_halves(0, 12, 4)
        S, B = ([o for o in h if not o.name.endswith(", 1)")] for h in (S, B))
        row = G.e2e_row([dataclasses.replace(o, queue=o.queue + 60.0) for o in S], B, 165.0)
        self.assertEqual(row.status, G.NOISE, row.value)
        self.assertEqual(row.note, "not enough runs yet: no size has 10 runs a half with its legs (4cpu: 4 and 4, 8cpu: 8 and 8)")
        self.assertEqual(G.canary_verdict([row], {}), [])

    def test_a_run_whose_4cpu_legs_are_all_reruns_has_no_queue_wait_and_is_not_a_run_of_the_size_for_the_new_row(self):
        # 24 runs a half with 10 queue copies each, so 4cpu has its 10 runs. Three of superci's copies are rerun attempts (queue None): the wall row still has their
        # wall, so it has the 10 runs, and the queue + wall row has 7: it is not judged for 4cpu, and says so.
        S, B = size_mix_halves(0, 24, 10)
        queue = sorted({o.run_id for o in S if G.shard_size(o.name) == "4cpu"})
        again = set(queue[:3])
        S = [dataclasses.replace(o, attempt=2, queue=None) if o.run_id in again and G.shard_size(o.name) == "4cpu" else o for o in S]
        self.assertTrue(size_state(G.shard_wall_row(S, B, 165.0), "4cpu").judged, "a rerun's wall is a wall")
        row = G.e2e_row(S, B, 165.0)
        self.assertFalse(size_state(row, "4cpu").judged, row.value)
        self.assertEqual(size_state(row, "4cpu").short_runs, (7, 10, G.MIN_SHARD_RUNS))


class QueuePlusWallSample(unittest.TestCase):
    """What a leg contributes to the queue + wall row, and why."""

    def one(self, **kw):
        base = dict(job_id=1, run_id=1, sha="", branch="", fleet="superci", ok=True, queue=5.0, wall=60.0)
        base.update(kw)
        return G.Obs(**base)

    def test_a_success_is_its_queue_plus_its_wall(self):
        self.assertEqual(G.e2e_sample([self.one()], 200.0), [65.0])

    def test_a_rerun_attempt_has_no_real_queue_wait_and_is_not_a_sample(self):
        self.assertEqual(G.e2e_sample([self.one(attempt=2, queue=None)], 200.0), [], "wall alone would time a different span than every other sample")
        self.assertEqual(G.wall_sample([self.one(attempt=2, queue=None)], 200.0), [60.0], "the wall row still counts it")

    def test_a_job_cancelled_after_it_started_is_a_lower_bound_of_queue_plus_wall(self):
        self.assertEqual(G.e2e_sample([self.one(ok=False, cancelled=True, wall=30.0)], 200.0), [35.0])

    def test_a_job_cancelled_in_the_queue_has_no_end_to_end_time_and_is_not_a_sample(self):
        gone = self.one(ok=False, cancelled=True, wall=None, queue=300.0)
        self.assertEqual(G.e2e_sample([gone], 200.0), [])
        self.assertEqual(G.queue_sample([gone]), [300.0], "the report-only queue rows still count it, as a lower bound")

    def test_a_timed_out_job_is_raised_to_the_ceiling_after_its_queue_and_a_plain_failure_is_nothing(self):
        self.assertEqual(G.e2e_sample([self.one(ok=False, timed_out=True, wall=150.0)], 200.0), [205.0])
        self.assertEqual(G.e2e_sample([self.one(ok=False, timed_out=True, wall=250.0)], 200.0), [255.0])
        self.assertEqual(G.e2e_sample([self.one(ok=False)], 200.0), [])

    def test_a_cancelled_run_is_a_sample_for_the_floor_only_when_it_ran(self):
        S, B = size_mix_halves(0, 12, G.MIN_SHARD_RUNS)
        keys = {k: None for k in {G.shard_key(o.name) for o in S if G.shard_size(o.name) == "4cpu"}}
        ran = [dataclasses.replace(o, ok=False, cancelled=True) if G.shard_size(o.name) == "4cpu" else o for o in S]
        self.assertEqual(G.size_runs(ran, B, 165.0, {"4cpu": [(k,) for k in keys]}, G.e2e_sample)["4cpu"], (G.MIN_SHARD_RUNS, G.MIN_SHARD_RUNS))
        never = [dataclasses.replace(o, ok=False, cancelled=True, wall=None) if G.shard_size(o.name) == "4cpu" else o for o in S]
        self.assertEqual(G.size_runs(never, B, 165.0, {"4cpu": [(k,) for k in keys]}, G.e2e_sample)["4cpu"], (0, G.MIN_SHARD_RUNS))


class QueuePlusWallBothSources(unittest.TestCase):
    """A superci leg reads the same from GitHub, matched to the window's records, as from the records alone."""

    def both(self, rec, gh):
        from_records = G.is_obs(G.synth_job(rec), {})
        (matched,) = G.with_record_walls([gh], [rec])
        from_github = G.is_obs(matched, {}, record_wall=True)
        return from_records, from_github

    def test_a_dispatched_leg_cancelled_while_it_waited_for_a_machine_is_cancelled_in_the_queue_read_either_way(self):
        # created at 0, its identity accepted it at +2 s (GitHub's runner_name and started_at), cancelled at +40 s before any machine began it: no record wall
        rec = record("c1", 40, None, "cancelled")
        gh = gh_job(1, 7, 1, "cancelled", 1_000_000.0, 1_000_002.0, 1_000_040.0)
        r, g = self.both(rec, gh)
        self.assertEqual((r.queue, r.wall), (40.0, None))
        self.assertEqual((g.queue, g.wall), (40.0, None), "on db54a3dc GitHub's read was queue 2 s and wall 38 s, a 40 s sample")
        self.assertEqual((G.e2e_sample([r], 200.0), G.e2e_sample([g], 200.0)), ([], []))
        self.assertEqual(G.queue_sample([g]), [40.0], "the report-only queue rows still count it, as a lower bound")

    def test_a_leg_cancelled_after_its_machine_began_it_is_the_same_lower_bound_read_either_way(self):
        rec = record("c2", 5, 30, "cancelled")
        gh = dict(gh_job(2, 7, 1, "cancelled", 1_000_000.0, 1_000_001.0, 1_000_035.0), runner_name=rec["runner"])
        r, g = self.both(rec, gh)
        self.assertEqual(((r.queue, r.wall), (g.queue, g.wall)), ((5.0, 30.0), (5.0, 30.0)))
        self.assertEqual(G.e2e_sample([g], 200.0), [35.0])

    def test_a_window_with_no_records_marks_nothing(self):
        gh = gh_job(3, 7, 1, "cancelled", 1_000_000.0, 1_000_002.0, 1_000_040.0)
        self.assertEqual(G.with_record_walls([gh], []), [gh], "with no records read, GitHub's own times stay, and the check says where its wall came from")


class QueuePlusWallReadiness(unittest.TestCase):
    def rows(self, S, B):
        return rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True))

    def test_the_readiness_row_names_the_new_row_and_a_size_that_fails_only_it_is_not_ready(self):
        S, B = size_mix_halves(0, 24, 10)
        clean = self.rows(S, B)
        self.assertEqual(want(clean, RAMP).value, "4cpu: queue + wall PASS, queue + wall tail PASS; 8cpu: queue + wall PASS, queue + wall tail PASS")
        slow = self.rows([dataclasses.replace(o, queue=o.queue + 40.0) if G.shard_size(o.name) == "4cpu" else o for o in S], B)
        self.assertEqual((slow[G.SHARD_ROW].status, slow[G.TAIL_ROW].status, slow[E2E].status), (G.PASS, G.PASS, G.FAIL))
        r = want(slow, RAMP)
        self.assertEqual(r.status, G.NOISE)
        self.assertEqual(r.value, "4cpu: queue + wall FAIL, queue + wall tail FAIL; 8cpu: queue + wall PASS, queue + wall tail PASS")
        self.assertEqual(r.note, "not ready: 4cpu queue + wall FAIL, queue + wall tail FAIL; 8cpu ready")
        self.assertIn("queue + wall", G.canary_line("unit-tests", 50, [], [], [], list(slow.values())))
        self.assertEqual(reasons_of(G.canary_verdict(list(slow.values()), {})), [E2E, E2E_TAIL])

    def test_a_size_judged_on_the_median_and_not_on_queue_plus_wall_is_not_ready_and_says_why(self):
        S, B = size_mix_halves(0, 24, 10)
        again = set(sorted({o.run_id for o in S if G.shard_size(o.name) == "4cpu"})[:3])
        S = [dataclasses.replace(o, attempt=2, queue=None) if o.run_id in again and G.shard_size(o.name) == "4cpu" else o for o in S]
        r = want(self.rows(S, B), RAMP)
        self.assertEqual(r.status, G.NOISE)
        self.assertEqual(r.note, "not ready: 4cpu queue + wall not judged (7 superci and 10 Blacksmith runs with 4cpu legs, under 10 a half), queue + wall tail not judged (0 of 8 shards with 10 legs a half); 8cpu ready")

    def test_the_row_is_still_report_only(self):
        self.assertNotIn(RAMP, G.ROLLBACK_ROWS)


def noisy_queues(obs, seed, mean):
    """`obs` with every leg's queue wait 1 s plus an exponential of mean `mean`: the waits of a plane, which a fixed 1 s hides."""
    rnd = random.Random(seed)
    return [dataclasses.replace(o, queue=1.0 + rnd.expovariate(1 / mean)) for o in obs]


class QueuePlusWallFalseRollbackAndPower(unittest.TestCase):
    """Equal halves with 10% of the runs 1.3x slower in every leg, as RunLevelTail, now with the new row and with queue waits that vary."""
    SEEDS = range(300)

    def rates(self, runs, queue_mean=None):
        e2e = anyrow = 0
        for seed in self.SEEDS:
            S, B = simulated_halves(seed, runs, run_tail_share=0.10)
            if queue_mean:
                S, B = noisy_queues(S, seed, queue_mean), noisy_queues(B, 10_000 + seed, queue_mean)
            rows, reasons = verdict_of(S, B)
            e2e += G.FAIL in (want(rows, E2E).status, want(rows, E2E_TAIL).status)
            anyrow += bool(reasons)
        return e2e, anyrow

    def test_equal_halves_with_a_run_level_tail_roll_back_in_at_most_2_percent_of_300_seeds_at_10_12_and_24_runs_a_half(self):
        for runs in (10, 12, 24):
            for queue_mean in (None, 3.0):
                e2e, anyrow = self.rates(runs, queue_mean)
                self.assertLessEqual(e2e / len(self.SEEDS), 0.02, f"{runs} runs a half, queue {queue_mean}: a new row (median or tail) failed {e2e} of {len(self.SEEDS)}")
                self.assertLessEqual(anyrow / len(self.SEEDS), 0.02, f"{runs} runs a half, queue {queue_mean}: {anyrow} of {len(self.SEEDS)} rolled back on some row")

    def test_the_halves_of_the_run_level_tail_are_judged_not_noise_on_the_new_row(self):
        rows = verdict_of(*simulated_halves(0, 10, run_tail_share=0.10))[0]
        self.assertEqual((want(rows, E2E).status, want(rows, E2E_TAIL).status), (G.PASS, G.PASS))

    def caught(self, queue_share, wall_factor, seeds=range(100), runs=24):
        """How many of `seeds` windows of `runs` runs a half the new row FAILs: superci's queue + wall is +25% = `queue_share` of Blacksmith's leg as extra queue wait
        and `wall_factor` on the wall. 4cpu is judged (10 queue copies a half)."""
        got = 0
        for seed in seeds:
            S, B = size_mix_halves(seed, runs, 10, r4=wall_factor, r8=wall_factor)
            S = [dataclasses.replace(o, queue=o.queue + queue_share * o.wall) for o in S]
            got += G.e2e_row(S, B, 165.0).status == G.FAIL
        return got

    def test_a_real_plus_25_percent_of_queue_plus_wall_is_caught_in_at_least_98_of_100_windows_at_24_runs_a_half(self):
        # superci's wall the same and its queue wait a quarter of a leg longer: the wall rows pass and only the new row can see it
        self.assertGreaterEqual(self.caught(0.25, 1.0), 98)
        # the same +25% with the wall slower too (wall +25%, queue as it was)
        self.assertGreaterEqual(self.caught(0.0, 1.25), 98)


class QueuePlusWallOnTheRealWindows(unittest.TestCase):
    """The 09:24Z window of Nov 28 (unit-tests@50, 11 superci runs of 12 and 18 Blacksmith) and the same window through both sources."""
    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp = SplitWindow.setUp
    run_gate = SplitWindow.run_gate
    line = SplitWindow.line

    def test_the_09_24z_window_keeps_as_it_did_and_the_new_row_does_not_fail(self):
        rest, records, since, now = load_split_fixture()
        code, out = self.run_gate(rest, records=records, now=now, extra=["--since", since])
        self.assertEqual(code, G.KEEP, out)
        self.assertTrue(self.line(out, "canary ").startswith("canary unit-tests@50: KEEP"), self.line(out, "canary "))
        self.assertTrue(self.line(out, "  PASS  queue + wall (per shard)"), out)
        self.assertRegex(self.line(out, "  PASS  queue + wall (per shard)"), r"8cpu 0\.9\d\dx over 30 \(p > 0\.01, stopped at \d+ of 2000 draws\)")
        self.assertRegex(self.line(out, "  NOISE queue wait p90"), r"no Blacksmith runs enough to compare yet: the split's Blacksmith half has 18, under 20",
                         "the queue rows did not decide this window: p90 was NOISE (a Blacksmith half under 20 runs) and p50 passed")
        self.assertTrue(self.line(out, "  PASS  queue wait p50"), out)

    def test_the_09_24z_window_has_the_new_row_on_the_median_and_the_8cpu_size_is_judged(self):
        rest, records, since, now = load_split_fixture()
        s = [o for o in (G.is_obs(G.synth_job(e), {}) for e in records) if o]
        b = [o for o in (G.is_obs(j, {}) for rid, br, c, js in rest for j in js if G.fleet_or_label(j) == "blacksmith") if o]
        row = G.e2e_row(s, b, 165.0)
        self.assertEqual(row.status, G.PASS, row.value)
        self.assertTrue(size_state(row, "8cpu").judged)
        self.assertFalse(size_state(row, "4cpu").judged)

    def test_a_dispatched_window_reads_the_same_queue_plus_wall_from_the_records_and_from_github(self):
        # RecordsWallNotGitHubs.window: superci's legs wait 30 s for an identity and 2 s for a machine, then run the same 60 s as Blacksmith's, which waited 2 s.
        # GitHub's `started_at` of a dispatched job is when its identity accepted it, a second after created_at: read from GitHub, the wait for the machine
        # must come from the record's start, not vanish between the queue and the wall.
        fixture = RecordsWallNotGitHubs
        fixture.setUp = SplitWindow.setUp
        window = fixture("test_a_dispatched_legs_wall_is_the_records_so_equal_halves_keep")
        window.setUp()
        runs, records = window.window()
        for source in ([], ["--superci-source", "github"]):
            code, out = window.run_gate(runs, records=records, extra=source)
            row = window.line(out, "  FAIL  queue + wall (per shard)")
            self.assertTrue(row, (source, out))
            self.assertRegex(row, r"8cpu 1\.[45]\d\dx over 10 \(p = ", (source, row))
            self.assertEqual(code, G.ROLLBACK, (source, window.line(out, "canary ")))
            self.assertIn("queue + wall (per shard)", window.line(out, "canary "))


# ---------------------------------------------------------------------------------------------------------------------
# A size the name does not carry. unit-tests names its legs `unit-tests (3, superci-8cpu, 8)`; mind-snapshot and verify-tools do not (`mind-snapshot (3)`), and their
# first @50 check read `KEEP [ramp: not ready: no superci leg with a machine size in the window]`: a key whose legs name no size was never judged per size. The size
# is then the one of the leg's runner label (superci-<n>cpu, blacksmith-<n>vcpu-*), from the listener's record for superci's and GitHub's job for Blacksmith's.
# ---------------------------------------------------------------------------------------------------------------------

def unsized_halves(runs, s_factor=1.0, s_queue_extra=0.0, shards=10, base=60.0):
    """(S, B): `shards` shards named `mind-snapshot (<k>)`, `runs` runs a half, on 4cpu labels on both fleets (gh_job's): no size in a name."""
    mk = lambda fleet_name, first, f, q: split_obs([gh_job(next(_jids), first + r, 1, "success", 1_000_000.0 + first + r, 1_000_000.0 + first + r + q, 1_000_000.0 + first + r + q + base * f * rw(r),
                                                          fleet=fleet_name, name=f"mind-snapshot ({k + 1})") for r in range(runs) for k in range(shards)])
    return mk("superci", 1000, s_factor, 1.0 + s_queue_extra), mk("blacksmith", 2000, 1.0, 1.0)


class SizeFromTheLabel(unittest.TestCase):
    def rows(self, S, B):
        return rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True))

    def test_a_split_of_legs_whose_names_carry_no_size_is_judged_as_4cpu_on_the_median_the_tail_and_queue_plus_wall(self):
        rows = self.rows(*unsized_halves(20))
        for name in (G.SHARD_ROW, G.TAIL_ROW, E2E, E2E_TAIL):
            row = want(rows, name)
            self.assertEqual(row.status, G.PASS, row)
            self.assertEqual([(x.size, x.judged) for x in row.sizes], [("4cpu", True)], row.value)
            self.assertRegex(row.value, r"4cpu \d\.\d{3}x over 10 \(p ", name)
            self.assertNotIn("unsized", row.value)

    def test_ramp_readiness_names_4cpu_and_is_ready(self):
        r = want(self.rows(*unsized_halves(20)), RAMP)
        self.assertEqual((r.status, r.note), (G.PASS, ""))
        self.assertEqual(r.value, "4cpu: queue + wall PASS, queue + wall tail PASS")

    def test_a_slow_4cpu_is_named_and_judged_on_every_row(self):
        rows = self.rows(*unsized_halves(20, s_factor=1.3))
        for name in (G.SHARD_ROW, G.TAIL_ROW, E2E, E2E_TAIL):
            self.assertEqual(want(rows, name).status, G.FAIL, name)
            self.assertIn("slower than chance allows on 4cpu (", want(rows, name).note)
        self.assertEqual(want(rows, RAMP).status, G.NOISE)
        self.assertRegex(want(rows, RAMP).note, r"^not ready: 4cpu queue \+ wall FAIL")

    def test_the_listeners_record_labels_place_superci_s_legs_and_githubs_job_labels_place_blacksmith_s(self):
        S = [o for o in (G.is_obs(G.synth_job(record(f"j{r}-{k}", 1.0, 60.0 * rw(r), name=f"mind-snapshot ({k})", run=100 + r, queued_at=1_000_000.0 + r)), {})
                         for r in range(20) for k in range(1, 11)) if o]
        _, B = unsized_halves(20)
        self.assertEqual({o.size for o in S}, {"4cpu"}, "record's labels: superci-4cpu")
        self.assertEqual({o.size for o in B}, {"4cpu"}, "GitHub's job labels: blacksmith-4vcpu-ubuntu-2404")
        for name in (G.SHARD_ROW, G.E2E_ROW):
            self.assertEqual([x.size for x in self.rows(S, B)[name].sizes], ["4cpu"], name)

    def test_the_size_in_a_name_wins_over_the_label_and_no_size_anywhere_is_still_unsized(self):
        # gh_job labels every superci leg superci-4cpu: unit-tests' names say 8cpu and are 8cpu
        S, B = run_halves([1.0] * 12, [1.0] * 12, cpus=8)
        self.assertEqual({G.shard_size(o.name) for o in S + B}, {"8cpu"})
        self.assertEqual([x.size for x in G.shard_wall_row(S, B, 165.0).sizes], ["8cpu"])
        bare = lambda obs: [dataclasses.replace(o, size="") for o in obs]
        S, B = unsized_halves(12)
        row = G.shard_wall_row(bare(S), bare(B), 165.0)
        self.assertEqual([x.size for x in row.sizes], [""], "no size in the name and none in the label: one unsized group, as before")
        self.assertIn("unsized", row.value)

    def test_the_label_size_of_a_leg(self):
        self.assertEqual(G.label_size(["superci-4cpu"]), "4cpu")
        self.assertEqual(G.label_size(["blacksmith-4vcpu-ubuntu-2404"]), "4cpu")
        self.assertEqual(G.label_size(["self-hosted", "superci-16cpu"]), "16cpu")
        self.assertEqual(G.label_size(["superci-4cpu-2"]), "4cpu", "a split set's label")
        self.assertEqual(G.label_size(["ubuntu-latest"]), "")
        self.assertEqual(G.label_size(None), "")


# ---------------------------------------------------------------------------------------------------------------------
# A plain key's p50 rows take the split's 10% (E2E_MARGIN): at most Blacksmith's p50 x 1.1, and a median over that is a rollback only when a run-permutation test at
# FALSE_ROLLBACK_RATE says it is beyond chance. Nov 29 14:28:05Z: unit-tests rolled back on `wall p50: 61.0 s vs <= B p50 60.0 s`, 1.7% slower.
# ---------------------------------------------------------------------------------------------------------------------

def plain_halves(s_wall, b_wall=60.0, s_queue=2.0, b_queue=2.0, s_runs=20, b_runs=40, half=0.5):
    """(S, B) of a plain key, a run a leg: superci's walls spread a little around `s_wall` and Blacksmith's around `b_wall`, their queue waits tight around theirs."""
    return (fleet(spread_around(s_wall, half, s_runs), spread_around(s_queue, 0.05, s_runs)),
            fleet(spread_around(b_wall, half, b_runs), spread_around(b_queue, 0.05, b_runs), fleet="blacksmith"))


def plain_verdict(S, B, ceiling=200.0):
    rows = G.evaluate_job(S, B, ceiling, [0.5] * 10)
    return rows_by_name(rows), G.canary_verdict(rows, {}), rows


class PlainKeyMargin(unittest.TestCase):
    def test_a_plain_key_at_61_s_against_blacksmiths_60_s_keeps(self):
        S, B = plain_halves(61.0)
        rows, reasons, rows_list = plain_verdict(S, B)
        self.assertEqual(reasons, [], "1.7% slower is inside the 10% margin: not a rollback (on d132747: `wall p50: 61.0 s vs <= B p50 60.0 s`)")
        self.assertNotEqual(rows["wall p50"].status, G.FAIL)
        self.assertTrue(G.canary_line("unit-tests", None, reasons, [], [], rows_list).startswith("canary unit-tests: KEEP"))

    def test_a_plain_key_9_percent_slower_keeps_and_one_17_percent_slower_rolls_back(self):
        rows, reasons, _ = plain_verdict(*plain_halves(65.4))
        self.assertEqual(reasons, [], "9% slower")
        S, B = plain_halves(70.0)
        rows, reasons, rows_list = plain_verdict(S, B)
        self.assertIn("wall p50", reasons_of(reasons))
        r = rows["wall p50"]
        self.assertEqual(r.status, G.FAIL, r)
        self.assertEqual(r.threshold, "<= B p50 60.0 s x 1.1")
        self.assertIn("beyond chance over the 10% margin", r.note)
        self.assertTrue(G.canary_line("unit-tests", None, reasons, [], [], rows_list).startswith("canary unit-tests: ROLL BACK (wall p50: 70.0 s vs <= B p50 60.0 s x 1.1"))

    def test_a_median_over_the_margin_that_chance_makes_is_noise_and_so_is_one_of_too_few_runs(self):
        noisy = fleet([55, 58, 67, 80, 95], [2.0] * 5)  # p50 67 over 1.1 x 60 = 66, from five runs spread 55 to 95
        _, B = plain_halves(60.0)
        r = plain_verdict(noisy, B)[0]["wall p50"]
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("not beyond chance", r.note)
        few = fleet([90.0] * 4, [2.0] * 4)  # 1.5x, from four runs
        r = plain_verdict(few, B)[0]["wall p50"]
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("under 5 each", r.note)

    def test_queue_wait_p50_takes_the_same_margin(self):
        S, B = plain_halves(60.0, s_queue=3.2, b_queue=3.0)
        rows, reasons, _ = plain_verdict(S, B)
        self.assertEqual(reasons, [], "6.7% longer queue wait: inside the margin")
        self.assertNotEqual(rows["queue wait p50"].status, G.FAIL)
        S, B = plain_halves(60.0, s_queue=4.0, b_queue=3.0)
        rows, reasons, _ = plain_verdict(S, B)
        self.assertEqual(rows["queue wait p50"].status, G.FAIL, rows["queue wait p50"])
        self.assertIn("queue wait p50", reasons_of(reasons))
        self.assertEqual(rows["queue wait p50"].threshold, "<= B p50 3.0 s x 1.1")

    def test_a_plain_key_over_its_ceiling_still_rolls_back_on_wall_p90_alone(self):
        S, B = plain_halves(61.0)
        rows, reasons, _ = plain_verdict(S, B, ceiling=60.5)
        self.assertEqual(reasons_of(reasons), ["wall p90"], "the p50 is inside the margin; the ceiling is megpt's own limit and stays strict")
        self.assertIn("ceiling 60.5", rows["wall p90"].threshold)

    def test_a_unit_tests_shaped_key_is_judged_plain_by_the_margin_and_a_split_one_by_its_own_rows(self):
        # unit-tests' legs are named `unit-tests (<shard>, <runner label>, <cpus>)` (the runner is a matrix value): ten 8cpu shards a run, 20 runs a half
        for factor, rolls in ((61 / 60, False), (70 / 60, True)):
            S, B = e2e_halves(20, s_queue=1.0, s_wall_factor=factor, wall=60.0, cpus=8)
            rows = G.evaluate_job(S, B, 165.0, [0.5] * 10)  # canary.sh passes --baseline-until for the plain entry `unit-tests`
            self.assertEqual("wall p50" in reasons_of(G.canary_verdict(rows, {})), rolls, (factor, rows_by_name(rows)["wall p50"]))
            self.assertTrue(G.canary_line("unit-tests", None, G.canary_verdict(rows, {}), [], [], rows).startswith("canary unit-tests: " + ("ROLL BACK" if rolls else "KEEP")))
        S, B = e2e_halves(20, s_queue=1.0, s_wall_factor=61 / 60, wall=60.0, cpus=8)
        rows = G.evaluate_job(S, B, 165.0, [0.5] * 10, split=True)  # and `unit-tests@50`: --split 50, the split's rows, no pooled p50
        self.assertNotIn("wall p50", [r.name for r in rows])
        self.assertEqual(G.canary_verdict(rows, {}), [])
        self.assertTrue(G.canary_line("unit-tests", 50, [], [], [], rows).startswith("canary unit-tests@50: KEEP"))


# ---------------------------------------------------------------------------------------------------------------------
# A plain key's wall p90 takes the same 10% (TAIL_MARGIN): at most Blacksmith's p90 x 1.1, and a p90 over that is a rollback only when a run-permutation test of the mean
# of the slowest 20% of pooled legs (superci's divided by 1.1, whole runs exchanged) says it is beyond chance at FALSE_ROLLBACK_RATE. The job's ceiling stays strict. On 12d2dcf the row was `at_most(p90, min(B p90 x 1.1, ceiling))`: a key 5-10% slower in
# its p90 rolled back at 14-45% of evaluations (CV 5-28%), and canaryd judges every tick.
# ---------------------------------------------------------------------------------------------------------------------

def stripe_runs(runs, legs, cv=0.10, run_cv=0.05, slow=1.0, tail=1.0, centre=60.0):
    """[[wall of each leg] for each run]: `runs` runs of `legs` legs, no sampling noise. A leg is at the quantile u of a lognormal(cv) around `centre`, the quantiles dealt out so every
    run holds a spread of them, and each run carries a weight at its own quantile of a lognormal(run_cv) (a big PR is slow in every shard). `slow` scales every wall; `tail` only the legs above the
    85th percentile, so the p50 stays and the pooled p90 moves by `tail`."""
    z = NormalDist().inv_cdf
    out = []
    for r in range(runs):
        walls = []
        for l in range(legs):
            u = (l * runs + (r * 3) % runs + 0.5) / (runs * legs)
            walls.append(centre * math.exp(run_cv * z((r + 0.5) / runs) + cv * z(u)) * slow * (tail if u > 0.85 else 1.0))
        out.append(walls)
    return out


def tail_obs(runs_walls, fleet_name, base):
    return [obs(w, 2.0, run=base + r, fleet=fleet_name) for r, walls in enumerate(runs_walls) for w in walls]


def tail_halves(s_runs=20, b_runs=40, legs=10, **kw):
    """(S, B) of a plain key: superci's `s_runs` runs, Blacksmith's `b_runs`, `legs` legs a run (unit-tests has ten shards)."""
    return tail_obs(stripe_runs(s_runs, legs, **kw), "superci", 10 ** 4), tail_obs(stripe_runs(b_runs, legs, run_cv=kw.get("run_cv", 0.05)), "blacksmith", 10 ** 5)


class PlainTailMargin(unittest.TestCase):
    def test_a_p90_12_percent_over_at_the_same_p50_is_inside_what_chance_makes_of_20_runs_and_keeps(self):
        # one leg a run, 20 runs against 40: the p90 of 20 legs is its 2nd and 3rd largest, and it moves by more than 10% on equal halves (it rolled back 14-45% of evaluations on 12d2dcf)
        S, B = tail_halves(legs=1, tail=1.12, run_cv=0.0)
        rows, reasons, rows_list = plain_verdict(S, B)
        r = rows["wall p90"]
        self.assertGreater(float(r.value.split()[0]), 1.1 * G.T.q(G.wall_sample(B, 200.0), 90), "the p90 is over Blacksmith's x 1.1, the old row's FAIL")
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("not beyond chance over the 10% margin", r.note)
        self.assertEqual(reasons, [])
        self.assertTrue(G.canary_line("unit-tests", None, reasons, [], [], rows_list).startswith("canary unit-tests: KEEP"))

    def test_a_key_whose_p90_is_exactly_at_the_margin_rolls_back_at_about_the_false_rollback_rate(self):
        # 150 seeded windows of one leg a run, 20 runs against 40 at CV 10%, superci's legs above the 85th percentile 10% slower (its p90 is exactly 1.1x, its p50 the same):
        # the null of the test, which rolls back at FALSE_ROLLBACK_RATE (1%; PROOF.md has the 1000-seed rate and the power table). The old row rolled back about half of them.
        z85, rolled = NormalDist().inv_cdf(0.85), 0
        for seed in range(150):
            rnd = random.Random(seed)
            wall = lambda f: 60.0 * math.exp(0.10 * (zz := rnd.gauss(0, 1))) * (f if zz > z85 else 1.0)
            B = [obs(wall(1.0), 2.0, fleet="blacksmith") for _ in range(40)]
            S = [obs(wall(1.1), 2.0) for _ in range(20)]
            rolled += "wall p90" in reasons_of(plain_verdict(S, B)[1])
        self.assertLessEqual(rolled, 3, f"{rolled} of 150 windows at the margin rolled back: over 2%")

    def test_a_key_20_percent_slower_is_caught_by_20_runs_a_half(self):
        S, B = tail_halves(slow=1.2)
        rows, reasons, _ = plain_verdict(S, B)
        r = rows["wall p90"]
        self.assertEqual(r.status, G.FAIL, r)
        self.assertIn("beyond chance over the 10% margin", r.note)
        self.assertIn("wall p90", reasons_of(reasons))
        self.assertIn(" x 1.1 = ", r.threshold)

    def test_a_heavy_tail_with_the_same_p50_is_caught(self):
        S, B = tail_halves(tail=1.3)  # the top 15% of legs 30% slower: the p90 is 1.3x, the p50 Blacksmith's
        rows, reasons, _ = plain_verdict(S, B)
        self.assertEqual(rows["wall p90"].status, G.FAIL, rows["wall p90"])
        self.assertIn("beyond chance over the 10% margin", rows["wall p90"].note)
        self.assertEqual(reasons_of(reasons), ["wall p90"], rows["wall p50"])

    def test_a_third_of_the_runs_slow_is_caught_though_the_p90_alone_cannot_tell_it_from_chance(self):
        # 6 of 20 one-leg runs at 150 s against Blacksmith's 90-110 s: the p90 is 150 whenever 3 of the 6 land on superci's half, which chance does about a third of the time
        # (a test of the p90 had p = 0.036); the mean of the slowest 20% of legs counts all six
        S = fleet(spread_around(80, 2, 14) + [150.0] * 6)
        r = plain_verdict(S, B)[0]["wall p90"]
        self.assertEqual(r.status, G.FAIL, r)
        self.assertIn("beyond chance over the 10% margin", r.note)

    def test_a_p90_inside_the_margin_passes_and_one_over_it_from_too_few_runs_is_noise(self):
        S, B = tail_halves(slow=1.0)
        self.assertEqual(plain_verdict(S, B)[0]["wall p90"].status, G.PASS)
        S, B = tail_halves(s_runs=12, slow=1.5)  # a p90 of 12 runs is the second-largest of them: CANARY_P90_RUNS a half or it is no tail
        r = plain_verdict(S, B)[0]["wall p90"]
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("under 20 each", r.note)
        S, B = tail_halves(b_runs=12, slow=1.5)
        self.assertEqual(plain_verdict(S, B)[0]["wall p90"].status, G.NOISE)

    def test_a_p90_over_the_ceiling_is_a_rollback_whatever_chance_says_and_one_over_the_margin_under_it_is_not(self):
        S, B = tail_halves(legs=1, tail=1.12, run_cv=0.0)
        p90 = G.T.q(G.wall_sample(S, None), 90)
        rows, reasons, _ = plain_verdict(S, B, ceiling=p90 + 50.0)
        self.assertEqual((rows["wall p90"].status, reasons), (G.NOISE, []), "over 1.1 x Blacksmith's p90 but inside the ceiling and inside chance")
        rows, reasons, _ = plain_verdict(S, B, ceiling=p90 - 0.5)
        self.assertEqual(rows["wall p90"].status, G.FAIL, rows["wall p90"])
        self.assertNotIn("beyond chance", rows["wall p90"].note, "the ceiling is megpt's own limit: no test stands between it and a rollback")
        self.assertEqual(reasons_of(reasons), ["wall p90"])
        self.assertIn(f"ceiling {p90 - 0.5:g}", rows["wall p90"].threshold)

    def test_whole_runs_are_the_exchanged_unit(self):
        # 3 of superci's 20 runs slow in every one of their 10 legs (x 1.5) against none of Blacksmith's 40: exchanging legs one by one, 30 slow legs of 200 against none of 400
        # is p = 0.0005 and a FAIL, but a run is slow in all its legs, and the 3 slow runs of the 60 all landing on a 20-run half is p = 0.04: not beyond chance at 1%
        flat = lambda slow_runs, n: [[60.0 * (1.5 if r < slow_runs else 1.0)] * 10 for r in range(n)]
        S, B = tail_obs(flat(3, 20), "superci", 10 ** 4), tail_obs(flat(0, 40), "blacksmith", 10 ** 5)
        r = plain_verdict(S, B)[0]["wall p90"]
        self.assertEqual(r.status, G.NOISE, r)
        self.assertIn("not beyond chance over the 10% margin", r.note)
        p = G.tail_margin_p(S, B, 200.0, G.wall_sample, 0.1, 1.0, "wall p90")  # alpha 1: every draw is made
        self.assertGreater(p, 0.02)
        self.assertLess(p, 0.08)

    def test_a_window_read_again_has_the_same_p_value(self):
        S, B = tail_halves(slow=1.2)
        note = lambda: plain_verdict(S, B)[0]["wall p90"].note
        self.assertRegex(note(), r"p = 0\.00\d,")
        self.assertEqual(note(), note(), "the draws are seeded from the window's run ids")


class NonSplitIsByteIdentical(unittest.TestCase):
    """Rows, verdicts and the printed table of a job that is not split, over a fixed set of windows, hashed on 3730a3c: the split's new row and its report-only queue rows
    touch nothing else. The pin moved on the plain p50 rows' margin (PlainKeyMargin): only those two rows' thresholds and statuses differ, no verdict here changed. It moved again on wall p90's chance test (PlainTailMargin): the note of its two FAILs."""

    def test_the_rows_the_verdicts_and_the_printed_table_are_what_they_were(self):
        import hashlib
        rnd = random.Random(5)

        def mk(fleet, walls, queues, ok=None, start=1):
            return [G.Obs(start + i, start + i, "a", "x", fleet, ok is None or ok[i], q, w, False, 1, False, "") for i, (w, q) in enumerate(zip(walls, queues))]
        base = mk("blacksmith", [100 + rnd.gauss(0, 8) for _ in range(60)], [3 + rnd.random() for _ in range(60)], start=1000)
        blob = ""
        for wf, qf, fails in ((0.8, 0.3, 0), (1.0, 1.0, 0), (1.3, 1.0, 0), (0.95, 4.0, 3), (1.0, 1.0, 5)):
            S = mk("superci", [wf * (100 + rnd.gauss(0, 8)) for _ in range(30)], [qf * (3 + rnd.random()) for _ in range(30)], ok=[i >= fails for i in range(30)])
            for ceiling in (200.0, None):
                rows = G.evaluate_job(S, base, ceiling, [0.5] * 10)
                blob += repr(rows) + repr(G.canary_verdict(rows, {})) + repr(G.canary_verdict(rows, {"superci-pull-listener-down": "ALARM"}))
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    G.print_rows("t", rows, "v")
                blob += buf.getvalue()
        self.assertEqual((hashlib.sha256(blob.encode()).hexdigest(), len(blob)), ("5e27106b051e12ccd17941470f3060fb585b09cc19cf03c73f6900d76355428f", 19838))  # moved twice: when the p50 rows took the 10% margin (the two p50 rows read `x 1.1`, the NOISE of a p50 inside it is a PASS) and when wall p90 took its chance test (the note of its two FAILs, the 1.3x windows, adds "beyond chance over the 10% margin (p = 0.0005, 30 and 60 runs)"): no status or verdict of these windows changed

    def test_a_job_that_is_not_split_has_no_new_row_and_its_queue_rows_carry_no_report_only_note(self):
        S, B = e2e_halves(20, s_queue=14.0, s_wall_factor=0.9)
        rows = rows_by_name(G.evaluate_job(S, B, 165.0, [0.5] * 10))
        self.assertNotIn(E2E, rows)
        for name in QUEUE_ROWS:
            self.assertNotIn("report-only", rows[name].note)


class CanaryResultFile(CanaryTree):
    """RESULT=<file> gets one JSON line for each job a tick looks at (canaryd.py, the listener's timer, keeps them as the canary's state), and
    ONCE=1 makes the watch one tick long: canaryd.py runs canary.sh once per due job and keeps the schedule itself."""

    KEEP = "print('canary verify-tools: KEEP')\n"

    def once(self, gate=KEEP, jobs=("verify-tools",), lasts=6, **extra):
        res = os.path.join(self.tmp, "result.jsonl")
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + lasts))
        env = dict(self.env, EVERY="600", LOG=self.tmp, RESULT=res, APP_REMAINING="4000")
        env.update(extra)
        p = subprocess.run(["bash", self.tree(gate), "2026-11-27T00:00:00Z", until, *jobs], env=env, capture_output=True, text=True, timeout=120)
        lines = []
        if os.path.exists(res):
            with open(res) as fh:
                lines = [json.loads(line) for line in fh if line.strip()]
        return p, lines

    def jobs(self, value):
        self.stateful_jobs()
        with open(self.env["JOBS_FILE"], "w") as fh:
            fh.write(value)

    def test_a_kept_check_is_its_verdict_line(self):
        p, lines = self.once(ONCE="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([(r["outcome"], r["job"], r["exit"]) for r in lines], [("verdict", "verify-tools", "0")], p.stdout)
        self.assertIn("canary verify-tools: KEEP", lines[0]["text"])
        self.assertTrue(lines[0]["out"].startswith(self.tmp), lines[0])

    def test_a_rollback_is_its_verdict_then_the_rollback_with_the_variable_before_and_after(self):
        self.jobs('["verify-tools","test-go"]')
        p, lines = self.once(gate="print('canary FAIL: stub')\nraise SystemExit(3)\n", ONCE="1")
        self.assertEqual([(r["outcome"], r["job"]) for r in lines], [("verdict", "verify-tools"), ("rollback", "verify-tools")], p.stdout + p.stderr)
        self.assertEqual(lines[0]["exit"], "3")
        self.assertIn("canary FAIL: stub", lines[1]["text"])
        self.assertEqual((lines[1]["before"], lines[1]["after"]), ('["verify-tools","test-go"]', '["test-go"]'))

    def test_a_rollback_github_refuses_is_a_rollback_failed_line(self):
        p, lines = self.once(gate="print('canary FAIL: stub')\nraise SystemExit(3)\n", ONCE="1", FAIL_WRITE_FOR=VARS_TOKEN, TOKEN_TIMEOUT="1", VT_TTL="0")
        self.assertEqual([r["outcome"] for r in lines], ["verdict", "rollback-failed"], p.stdout + p.stderr)
        self.assertIn("ROLLBACK FAILED", lines[1]["text"])

    def test_a_job_under_the_budget_floor_is_a_nocheck_line_that_says_why(self):
        p, lines = self.once(ONCE="1", APP_REMAINING="100")
        self.assertEqual([(r["outcome"], r["job"]) for r in lines], [("nocheck", "verify-tools")], p.stdout)
        self.assertIn("100 GitHub reads left", lines[0]["text"])

    def test_a_job_off_the_list_and_a_variable_deleted_are_lines_too(self):
        self.jobs('["other"]')
        _, lines = self.once(ONCE="1")
        self.assertEqual([r["outcome"] for r in lines], ["unlisted"])
        os.remove(self.env["JOBS_FILE"])
        os.remove(os.path.join(self.tmp, "result.jsonl"))
        _, lines = self.once(ONCE="1")
        self.assertEqual([r["outcome"] for r in lines], ["unset"])

    def test_no_result_file_is_written_unless_asked(self):
        p, lines = self.once(ONCE="1", RESULT="")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "result.jsonl")))


class TokenOnTheListener(unittest.TestCase):
    """canaryd.py runs on the listener, whose admin endpoint is its own localhost:8080: SUPERCI_TOKEN_LOCAL=1 asks it there, with no ssh.sh."""

    def test_the_token_is_asked_of_localhost_with_curl_and_no_ssh(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        log = os.path.join(d, "curl.log")
        for name, body in {"curl": f'printf "%s\\n" "$*" >> {log}\nprintf \'{{"token":"{VARS_TOKEN}","expires":"2999-01-01T00:00:00Z"}}\\n200\\n\'\n',
                           "ssh": f'echo ssh >> {log}\nexit 255\n', "aws": f'echo aws >> {log}\nexit 255\n'}.items():
            path = os.path.join(d, name)
            with open(path, "w") as fh:
                fh.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("SUPERCI_TEST", "SUPERCI_APP_TOKEN_CMD")}
        env.update(PATH=d + os.pathsep + os.environ["PATH"], SUPERCI_TOKEN_LOCAL="1")
        p = subprocess.run([sys.executable, "-B", T.apptoken.__file__, "variables"], env=env, capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (0, VARS_TOKEN), p.stderr)
        with open(log) as fh:
            calls = fh.read().splitlines()
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("localhost:8080/github/token?scope=variables", calls[0])


class CostIsReportOnly(unittest.TestCase):
    """andrew's ruling (Nov 29): about as fast and reliable is good enough, so cost never holds, demotes or rolls back a key. A split whose superci legs
    cost hundreds of times Blacksmith's is still KEEP and ramp-ready, which is what canaryd promotes on, and its cost is printed beside the verdict."""
    job, workflow = SplitWindow.job, SplitWindow.workflow
    setUp, run_gate, line = SplitWindow.setUp, SplitWindow.run_gate, SplitWindow.line

    def window(self, usd):
        """12 runs a half, each with 8 shards of 8cpu legs of equal walls on both fleets, and a job.record of each superci leg costing `usd`."""
        runs, records = [], []
        for half, first in (("superci", 100), ("blacksmith", 200)):
            for r in range(12):
                rid, jobs = first + r, []
                for k in range(8):
                    at, wall = NOW - 3000 + 60 * r, 60.0 * (1 + 0.01 * ((r + k) % 5))
                    label = "superci-8cpu" if half == "superci" else "blacksmith-8vcpu-ubuntu-2404"
                    j = gh_job(rid * 100 + k, rid, 1, "success", at, at + 2, at + 2 + wall, fleet=half, name=f"unit-tests ({k}, {label}, 8)", sha=f"sha{rid}", branch="pr")
                    j.update(labels=[label], steps=[], **({"runner_name": f"superci-id-8cpu-{k}"} if half == "superci" else {}))
                    jobs.append(j)
                    if half == "superci":
                        records.append({"run": rid, "job": f"rec-{rid}-{k}", "name": j["name"], "labels": [label], "runner": j["runner_name"], "conclusion": "success",
                                        "workflow_ref": "Authentic-Intelligence/megpt-mono/.github/workflows/lint-test-backend.yml@refs/pull/1/merge",
                                        "queue_time": j["created_at"], "start_time": j["started_at"], "finish_time": j["completed_at"], "partial": False, "dispatch": True,
                                        "queue_ms": 2000, "wall_ms": int(wall * 1000), "set": "superci-8cpu", "usd": usd, "busy_usd": usd})
                runs.append((rid, "pr", "success", jobs))
        return runs, records

    def test_a_key_far_over_blacksmiths_cost_is_still_kept_and_ramp_ready(self):
        lines, saved = {}, G.window_spend
        self.addCleanup(setattr, G, "window_spend", saved)
        for usd in (0.001, 5.0):
            runs, records = self.window(usd)
            G.window_spend = lambda profile, lo, hi, usd=usd: (usd * 96 * 10, 24, 24)  # the listener's SpendPerHourUSD over the window: idle pools included, ten times the jobs'
            code, out = self.run_gate(runs, records=records)
            self.assertEqual(code, G.KEEP, out)
            lines[usd] = (self.line(out, "canary "), self.line(out, "  cost superci-8cpu"))
        self.assertEqual(lines[5.0][0], "canary unit-tests@50: KEEP   [ramp: ready]", "a promotable KEEP (canaryd.promotable) at any cost")
        self.assertEqual(lines[5.0][0], lines[0.001][0], "the verdict is the same at a fifth of a cent a job and at $5")
        ratio = float(re.search(r"busy ([\d.]+)x", lines[5.0][1]).group(1))
        self.assertGreater(ratio, 100, f"superci is far over Blacksmith's cost, and the check says so: {lines[5.0][1]}")
        self.assertRegex(out, r"cost of the window .*: AWS \d{3,}\.\d\dx", "the window's whole spend too, report-only")

# GitHub for gate.py run as the canary runs it: a world file of runs and their jobs, the App's core budget (START less each read), and a log of
# each read with the budget left before it. GET /rate_limit is no read, as on GitHub.
class KeyInSeveralWorkflows(unittest.TestCase):
    """A job whose legs are in the runs of several workflows (keymap.py's `legs`: a reusable workflow's callers, and its own runs) is judged on the legs of
    all of them, as a split: gate.py job --split 50 --workflow A --job-name PATTERN-A --also-leg B=PATTERN-B --bare-name NAME. LIB is the called workflow
    (its own runs, bare name), A and B its callers (`<caller job> / <name>`)."""
    LIB, A, B = "lib.yml", "caller-a.yml", "caller-b.yml"
    LEG = {LIB: "verify-tools", A: "a-job / verify-tools", B: "b-job / verify-tools"}
    OPTS = ("--split", "50", "--bare-name", "verify-tools", "--workflow", A, "--job-name", LEG[A], "--also-leg", f"{B}={LEG[B]}")

    def world(self, now, workflows=(A, B), noise=True, failing=()):
        """Each workflow's runs, 8 of them in the window, the even ones on superci and the odd on Blacksmith, each with its leg and a job that is no leg; with
        `noise` the other caller's leg name and the bare name in a caller's first run too, failing. `failing`: (workflow, index) of superci legs that fail."""
        self.runs, FakeGitHub.runs_jobs, rid, self.rid = {w: [] for w in workflows}, {}, 100, {}
        other = {self.A: self.B, self.B: self.A}
        for wf in workflows:
            for i in range(8):
                rid += 1
                fl = "superci" if i % 2 == 0 else "blacksmith"
                made = now - 3000 + 10 * rid
                end = made + (81 if fl == "superci" else 103)
                bad = "failure" if (wf, i) in failing else "success"
                jobs = [gh_job(rid * 10 + 1, rid, 1, bad, made, made + (1 if fl == "superci" else 3), end, fleet=fl, name=self.LEG[wf]),
                        gh_job(rid * 10 + 2, rid, 1, "success", made, made + 1, made + 11, fleet=fl, name="lint")]
                if noise and i == 0 and wf in other:
                    jobs += [gh_job(rid * 10 + k, rid, 1, "failure", made, made + 1, made + 11, fleet=fl, name=name) for k, name in ((3, self.LEG[other[wf]]), (4, "verify-tools"))]
                FakeGitHub.runs_jobs[rid] = jobs
                self.rid[(wf, i)] = rid
                self.runs[wf].append({"id": rid, "created_at": jobs[0]["created_at"], "head_branch": "ci/load-1", "status": "completed", "event": "push"})

    def run_gate(self, now, extra=(), records=None):
        """cmd_job over the world: (exit code, stdout); an argument gate.py does not know is a refusal (code "refused", its message), not an error. records: the
        listener's job records, read as superci's side (--superci-source events) instead of GitHub's."""
        saved = (G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events, G.alarm_states)
        self.listed = []
        G.T.GitHub = FakeGitHub
        G.runs_of = lambda gh, wf, lo, hi: (self.listed.append(wf), [r for r in self.runs.get(wf, []) if lo <= T.ts(r["created_at"]) <= hi])[1]
        G.T.gather = lambda *a, **k: {}
        G.T.build = lambda j, ev: type("TL", (), {"wall": 1.0, "unexplained": 0.5})()
        G.T.listener_events = lambda profile, lo, hi, where=None: records or []
        G.alarm_states = lambda *a, **k: {}
        try:
            with tempfile.TemporaryDirectory() as d:
                limits = os.path.join(d, "limits.tsv")
                with open(limits, "w") as fh:
                    fh.write("lint-test-backend.yml\tverify-tools\t200\tx\n")
                err = io.StringIO()
                try:
                    with contextlib.redirect_stderr(err):
                        a = G.build_parser().parse_args(["--cache", d, "job", "verify-tools", "--branch-glob", "ci/*", "--limits", limits, "--since", T.iso(now - 7200),
                                                         "--superci-source", "events" if records is not None else "github", *extra])
                except SystemExit:
                    return "refused", err.getvalue()[-300:]
                buf = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf):
                        code = a.fn(a)
                except SystemExit as e:  # the command's own refusal
                    return ("refused-by-gate" if isinstance(e, getattr(G, "Refused", ())) else "exit"), str(e.code)
                return code, buf.getvalue()
        finally:
            G.T.GitHub, G.runs_of, G.T.gather, G.T.build, G.T.listener_events, G.alarm_states = saved

    def test_the_legs_of_both_callers_runs_are_judged_and_each_workflow_is_listed_once(self):
        now = time.time()
        self.world(now, noise=False)
        code, out = self.run_gate(now, self.OPTS)
        self.assertIn(code, (0, 1), out)
        self.assertRegex(out, r"failures \(superci\)\s+0 of 8", "4 superci runs of each caller's workflow")
        self.assertEqual(sorted(self.listed), [self.A, self.B], "one listing of each workflow")
        self.assertIn(f"workflow {self.A}, {self.B}", out)

    def test_a_job_is_a_leg_only_by_the_name_its_own_workflow_gives_it(self):
        now = time.time()
        self.world(now)  # the other caller's leg name, the bare name and `lint` are in the runs too, failing or not
        code, out = self.run_gate(now, self.OPTS)
        self.assertIn(code, (0, 1), out)
        self.assertRegex(out, r"failures \(superci\)\s+0 of 8", "a failing job named as the other caller's leg, or bare, is no leg of this workflow")

    def test_a_failing_leg_in_the_second_callers_runs_is_counted(self):
        now = time.time()
        self.world(now, noise=False, failing={(self.B, 0), (self.B, 2)})
        code, out = self.run_gate(now, self.OPTS)
        self.assertRegex(out, r"failures \(superci\)\s+2 of 8")

    def test_a_canary_line_never_says_such_a_key_is_ready_to_ramp(self):
        now = time.time()
        self.world(now, noise=False)
        code, out = self.run_gate(now, self.OPTS + ("--canary",))
        line = next((l for l in out.splitlines() if l.startswith("canary ")), out)
        self.assertIn("[ramp: no, a key judged over several workflows is judged only as a split]", line, "a promotion would leave it with no check: the whole job is refused")
        self.assertNotIn("[ramp: ready]", line)

    def test_a_whole_job_with_legs_in_several_workflows_is_refused_not_pooled_across_callers(self):
        now = time.time()
        self.world(now)
        code, out = self.run_gate(now, ("--workflow", self.A, "--job-name", self.LEG[self.A], "--also-leg", f"{self.B}={self.LEG[self.B]}"))
        self.assertEqual(code, "refused-by-gate", out)
        self.assertIn("is judged only as a split", out)
        self.assertEqual(self.listed, [], "and nothing is read")

    def test_an_also_leg_that_is_not_a_workflow_and_a_pattern_is_refused(self):
        now = time.time()
        self.world(now)
        code, out = self.run_gate(now, ("--split", "50", "--workflow", self.A, "--also-leg", "caller-b.yml"))
        self.assertEqual(code, "exit", out)
        self.assertIn("--also-leg 'caller-b.yml' is not WORKFLOW=PATTERN", out)

    def test_each_leg_is_named_as_its_shard_in_its_callers_runs(self):
        self.assertTrue(hasattr(G, "leg_namer"), "the gate names each leg of a key in several workflows")
        leg_of = G.leg_namer([(self.LIB, "verify-tools"), (self.A, "a-job / verify-tools"), (self.B, "page * / verify-tools")], "verify-tools")
        self.assertEqual(leg_of(self.LIB, "verify-tools (2)"), ("verify-tools (2)", None), "the own run's leg: its name")
        self.assertEqual(leg_of(self.A, "verify-tools (2)", True), ("a-job / verify-tools (2)", None), "a record's bare name in a caller's run: REST's name")
        self.assertEqual(leg_of(self.A, "verify-tools (2)"), (None, "no"), "REST's never is bare there: that is another job")
        self.assertEqual(leg_of(self.A, "a-job / verify-tools (2)"), ("a-job / verify-tools (2)", None), "REST's name: as it is")
        self.assertEqual(leg_of(self.B, "verify-tools (2)", True), ("page * / verify-tools (2)", None), "a caller named by an expression: the record cannot tell the page")
        self.assertEqual(leg_of(self.B, "page 7 / verify-tools (2)"), ("page * / verify-tools (2)", None), "so REST's name is the same shard")
        self.assertEqual(leg_of(self.A, "b-job / verify-tools"), (None, "no"))
        self.assertEqual(leg_of("other.yml", "verify-tools"), (None, "no"))
        two = G.leg_namer([(self.A, "one / verify-tools"), (self.A, "two / verify-tools")], "verify-tools")
        self.assertEqual(two(self.A, "verify-tools", True), (None, "ambiguous"), "two caller jobs of one workflow: a bare name does not tell")
        self.assertEqual(two(self.A, "two / verify-tools"), ("two / verify-tools", None))


class KeyInSeveralWorkflowsRecords(unittest.TestCase):
    """The same key judged from the listener's job records, superci's side of production's gate. The listener writes a record with the workflow of the CALLED
    file (`JobWorkflowRef`) and the job's name from its message, without the caller's prefix; a dispatched job's record has the CALLER's file instead
    (`github.workflow_ref` of the job request). Either way the caller is the workflow of the run the record belongs to."""
    LIB, A, B = KeyInSeveralWorkflows.LIB, KeyInSeveralWorkflows.A, KeyInSeveralWorkflows.B
    LEG, OPTS = KeyInSeveralWorkflows.LEG, KeyInSeveralWorkflows.OPTS

    def check(self, shape, extra_records=(), failing=()):
        """(code, output, the gate's observations by fleet): superci's 4 runs of each caller are records of `shape` (called: workflow_ref the called file and the bare name; dispatch: the
        caller's file, `dispatch`, the bare name too), Blacksmith's 4 runs of each are REST."""
        now = time.time()
        host = KeyInSeveralWorkflows()
        host.world(now, workflows=(self.A, self.B), noise=False)
        recs = []
        for wf in (self.A, self.B):
            for i in range(0, 8, 2):
                rid = host.rid[(wf, i)]
                made = now - 3000 + 10 * rid
                e = record(f"{wf[:8]}{i}", 1, 81, "failure" if (wf, i) in failing else "success", queued_at=made, name="verify-tools", run=rid, branch="ci/load-1",
                           workflow=self.LIB if shape == "called" else wf)
                recs.append(dict(e, runner="superci-i-1", **({"dispatch": True} if shape == "dispatch" else {})))
        code, out = host.run_gate(now, self.OPTS, records=recs + list(extra_records))
        return code, out, host

    def test_records_of_the_called_file_are_the_callers_legs_and_pair_with_blacksmiths(self):
        code, out, host = self.check("called")
        self.assertIn(code, (0, 1), out)
        self.assertRegex(out, r"failures \(superci\)\s+0 of 8", out)
        self.assertRegex(out, r"8 jobs from the listener's job records", "4 records of each caller's runs: the run's workflow, not the record's, says the caller")
        self.assertIn("2 shards paired of 2 seen (0 on superci only, 0 on Blacksmith only)", out, "a record's leg pairs with Blacksmith's in its own caller's runs")
        self.assertIn("a-job / verify-tools: superci 81.0 s (4 legs) / Blacksmith 100.0 s (4 legs)", out)
        self.assertIn("b-job / verify-tools: superci 81.0 s (4 legs) / Blacksmith 100.0 s (4 legs)", out)
        self.assertIn("0 named like a leg whose run the listing lacks", out)

    def test_a_dispatched_records_caller_file_and_its_rest_job_name_match_the_same_leg(self):
        code, out, host = self.check("dispatch")
        self.assertIn(code, (0, 1), out)
        self.assertRegex(out, r"8 jobs from the listener's job records \(GitHub read for the created_at of 8 dispatched jobs\)", out)
        self.assertRegex(out, r"PASS\s+dispatched wait from GitHub\s+8 of 8", "each dispatched record is found among its run's REST jobs, by the leg's name")
        self.assertIn("2 shards paired of 2 seen", out)

    def test_a_record_whose_run_is_not_listed_is_left_out_and_counted_not_guessed(self):
        stray = record("stray", 1, 81, run=999999, queued_at=time.time() - 1800, name="verify-tools", workflow=self.LIB)
        other = record("other", 1, 81, run=999998, queued_at=time.time() - 1800, name="something else", workflow=self.LIB)
        code, out, host = self.check("called", extra_records=[stray, other])
        self.assertRegex(out, r"8 jobs from the listener's job records", "the stray is not a leg")
        self.assertIn("1 named like a leg whose run the listing lacks", out)

    def test_a_failing_record_in_the_second_callers_run_is_counted(self):
        code, out, host = self.check("called", failing={(self.B, 0), (self.B, 2)})
        self.assertRegex(out, r"failures \(superci\)\s+2 of 8", out)


WORLD_GH = r'''#!/usr/bin/env python3
import fcntl, json, os, re, sys
from datetime import datetime, timezone
w = json.load(open(os.environ["WORLD"]))
args = sys.argv[1:]
lock = open(os.environ["WORLD"] + ".lock", "a")
fcntl.flock(lock, fcntl.LOCK_EX)  # gate.py reads with 12 workers: the budget is one counter
count = int(open(os.environ["WORLD"] + ".count").read() or 0) if os.path.exists(os.environ["WORLD"] + ".count") else 0
if args[:2] == ["api", "rate_limit"]:
    print(w["start"] - count); sys.exit(0)
path = next(a for a in args[1:] if a.startswith("repos/"))
open(os.environ["WORLD"] + ".count", "w").write(str(count + 1))
open(os.environ["WORLD"] + ".log", "a").write(f"{w['start'] - count}\t{path}\n")
lock.close()
ts = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
m = re.search(r"actions/workflows/([^/]+)/runs\?created=([^.]+)\.\.([^&]+)&per_page=(\d+)(?:&page=(\d+))?", path)
if m:
    ids = w.get("by_workflow", {}).get(m.group(1))  # a world of several workflows lists each one's runs; else every workflow lists them all
    runs = [r for r in w["runs"] if (ids is None or r["id"] in ids) and ts(m.group(2)) <= ts(r["created_at"]) <= ts(m.group(3))]
    per, page = int(m.group(4)), int(m.group(5) or 1)
    print(json.dumps({"total_count": len(runs), "workflow_runs": runs[(page - 1) * per: page * per]})); sys.exit(0)
m = re.search(r"actions/runs/(\d+)/jobs", path)
if m:
    jobs = w["jobs"].get(m.group(1), [])
    print(json.dumps({"total_count": len(jobs), "jobs": jobs})); sys.exit(0)
print("gh: Not Found (HTTP 404)", file=sys.stderr); sys.exit(1)
'''


class CanaryReads(unittest.TestCase):
    """gate.py's GitHub reads as the canary makes them at about 120 keys: one listing of a workflow a tick for every check of it, a run's jobs
    read once, when it has ended, and no read once the App's budget is down to the floor (--min-remaining)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "bin"))
        with open(os.path.join(self.tmp, "bin", "gh"), "w") as fh:
            fh.write(WORLD_GH)
        os.chmod(os.path.join(self.tmp, "bin", "gh"), 0o755)
        self.world, self.limits = os.path.join(self.tmp, "world.json"), os.path.join(self.tmp, "limits.tsv")
        with open(self.limits, "w") as fh:
            fh.write("lint-test-backend.yml\tverify-tools\t200\tx\n")
        self.now = time.time()

    def set_world(self, runs, start=4000, done=lambda r: True, by_workflow=None):
        jobs = {}
        for r in runs:
            t = T.iso(T.ts(r["created_at"]) + 5)
            jobs[str(r["id"])] = [dict(gh_job(r["id"] * 10 + k, 0, 1, "success" if done(r) else None, 0, 1, 61, fleet="blacksmith"), run_id=r["id"], name=name,
                                       created_at=r["created_at"], started_at=t, completed_at=T.iso(T.ts(t) + 60) if done(r) else None)
                                  for k, name in enumerate(("verify-tools", "mind-snapshot"))]
            r["status"] = "completed" if done(r) else "in_progress"
        with open(self.world, "w") as fh:
            json.dump({"start": start, "runs": runs, "jobs": jobs, "by_workflow": by_workflow or {}}, fh)

    def runs(self, n):
        return [{"id": 100 + i, "created_at": T.iso(self.now - 7000 + 20 * i), "head_branch": "main", "head_sha": f"s{i}", "event": "pull_request"} for i in range(n)]

    def gate(self, job, *extra):
        env = dict(os.environ, PATH=os.path.join(self.tmp, "bin") + os.pathsep + os.environ["PATH"], WORLD=self.world)
        return subprocess.run([sys.executable, "-B", os.path.join(HERE, "gate.py"), "--cache", os.path.join(self.tmp, "cache"), "job", job, "--branch-glob", "*",
                               "--limits", self.limits, "--superci-source", "github", "--since", T.iso(self.now - 7200), *extra],
                              env=env, capture_output=True, text=True, timeout=120)

    def reads(self):
        try:
            with open(self.world + ".log") as fh:
                out = [line.rstrip("\n").split("\t") for line in fh]
        except FileNotFoundError:
            out = []
        open(self.world + ".log", "w").close()
        return [(int(left), path) for left, path in out]

    def test_the_budget_stops_reads_before_the_floor(self):
        self.set_world(self.runs(300), start=1700)
        p = self.gate("verify-tools", "--min-remaining", "1500", "--split", "50")
        reads = self.reads()
        self.assertEqual(p.returncode, 2, p.stdout[-500:] + p.stderr[-500:])
        self.assertIn("used up to its floor", p.stderr)
        self.assertTrue(reads, "it read until the floor")
        self.assertGreater(min(left for left, _ in reads), 1500, "no read was made with 1,500 or fewer left: the last one left 1,500 at least")
        self.assertLess(len(reads), 1 + 3 + 300, "and it stopped before reading every run's jobs")

    def test_the_checks_of_a_tick_share_one_listing_and_read_a_run_once_it_has_ended(self):
        runs = self.runs(30)
        self.set_world(runs, done=lambda r: r["id"] < 125)
        tick = str(int(self.now))
        self.gate("verify-tools", "--split", "50", "--share-tick", tick, "--min-remaining", "1500")
        first = [path for _, path in self.reads()]
        self.assertEqual(sum("/runs?" in path for path in first), 2, f"one listing: its total, then its one page ({first})")
        self.assertEqual(sorted(int(path.split("runs/")[1].split("/")[0]) for path in first if "/jobs" in path), list(range(100, 125)),
                         "the jobs of each ended run, and of no run in flight")
        self.gate("mind-snapshot", "--split", "50", "--share-tick", tick, "--min-remaining", "1500")
        self.assertEqual(self.reads(), [], "a second key of the workflow in the same tick reads nothing")
        self.set_world(runs)  # the 5 runs in flight have ended
        self.gate("verify-tools", "--split", "50", "--share-tick", str(int(self.now) + 900), "--min-remaining", "1500")
        later = [path for _, path in self.reads()]
        self.assertEqual(sum("/runs?" in path for path in later), 2, later)
        self.assertEqual(sorted(int(path.split("runs/")[1].split("/")[0]) for path in later if "/jobs" in path), list(range(125, 130)),
                         "the next tick reads the runs that ended since, and no run already read")


    def test_a_plain_keys_baseline_is_listed_once_and_only_its_recent_window_each_tick(self):
        runs = [{"id": 100 + i, "created_at": T.iso(self.now - 30 * 3600 + 3600 * i), "head_branch": "main", "head_sha": f"s{i}", "event": "pull_request"} for i in range(30)]
        self.set_world(runs)
        since = T.iso(self.now - 4 * 3600)
        for tick in (int(self.now), int(self.now) + 900):
            self.gate("verify-tools", "--baseline-until", since, "--share-tick", str(tick), "--window-hours", "24", "--min-remaining", "1500")
            listings = [path for _, path in self.reads() if "/runs?" in path]
            if tick == int(self.now):
                self.assertTrue(any(T.iso(self.now - 28 * 3600)[:13] in p for p in listings), f"the baseline's own window is listed ({listings})")
            else:
                self.assertEqual(len(listings), 2, f"the next tick lists only the runs since the last listing ({listings})")
    def test_a_key_in_two_workflows_lists_each_once_for_every_key_of_the_tick(self):
        a, b = self.runs(4), [dict(r, id=r["id"] + 100) for r in self.runs(4)]
        self.set_world(a + b, by_workflow={"caller-a.yml": [r["id"] for r in a], "caller-b.yml": [r["id"] for r in b]})
        tick = str(int(self.now))
        p = self.gate("verify-tools", "--workflow", "caller-a.yml", "--also-leg", "caller-b.yml=mind-snapshot", "--split", "50", "--share-tick", tick, "--min-remaining", "1500")
        first = [path for _, path in self.reads()]
        listed = collections.Counter(path.split("/workflows/")[1].split("/")[0] for path in first if "/workflows/" in path)
        self.assertEqual(dict(listed), {"caller-a.yml": 2, "caller-b.yml": 2}, f"each workflow's runs listed once (its total, then its one page): {first} {p.stderr[-300:]}")
        self.assertEqual(sorted(int(path.split("runs/")[1].split("/")[0]) for path in first if "/jobs" in path), sorted(r["id"] for r in a + b), "the jobs of every run of both")
        self.gate("mind-snapshot", "--workflow", "caller-b.yml", "--split", "50", "--share-tick", tick, "--min-remaining", "1500")
        self.assertEqual(self.reads(), [], "a second key of one of the workflows, in the same tick, reads nothing: the listing and the jobs are shared")


if __name__ == "__main__":
    unittest.main()
