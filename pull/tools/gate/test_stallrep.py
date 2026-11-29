import json
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stallrep as S  # noqa: E402

T0 = 1_795_890_000.0


def iso(t):
    return S.T.iso(t)


def step(name, start, secs):
    return {"name": name, "started_at": iso(T0 + start), "completed_at": iso(T0 + start + secs)}


def job(jid, run, name, runner, start=0.0, end=300.0, steps=()):
    return {"id": jid, "run_id": run, "name": name, "runner_name": runner, "runner_group_name": "superci-pull" if runner.startswith("superci-") else "Default",
            "labels": [], "started_at": iso(T0 + start), "completed_at": iso(T0 + end), "steps": list(steps)}


class SlowSetupStep(unittest.TestCase):
    def test_set_up_job_and_unnamed_uses_steps_over_20_s_are_found(self):
        for name in ("Set up job", "Run ./.github/actions/apt-archive-cache", "Run actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1"):
            self.assertEqual(S.slow_setup_step(job(1, 1, "x", "superci-id-8cpu-1", steps=[step(name, 0, 36)])), name)

    def test_20_s_or_less_a_run_step_and_a_named_step_are_not(self):
        self.assertIsNone(S.slow_setup_step(job(1, 1, "x", "r", steps=[step("Set up job", 0, 20)])))
        self.assertIsNone(S.slow_setup_step(job(1, 1, "x", "r", steps=[step("Run tests", 0, 300), step("Run bun install", 0, 60)])))

    def test_the_first_slow_one_is_named(self):
        j = job(1, 1, "x", "r", steps=[step("Set up job", 0, 2), step("Run ./.github/actions/a", 2, 127), step("Run actions/b@v1", 130, 40)])
        self.assertEqual(S.slow_setup_step(j), "Run ./.github/actions/a")


class StallSeconds(unittest.TestCase):
    # Nov 28: job 141066052922's lines (lane note), and job 141066052973's "Set up job", whose 36 s silence followed a
    # tarball download, not the info call
    FAILED = ("2026-11-28T17:57:30.5230000Z Prepare all required actions\n"
              "2026-11-28T17:57:30.5231000Z Getting action download info\n"
              "2026-11-28T17:59:10.5240000Z Failed to resolve action download info. Error: The HTTP request timed out after 00:01:40.\n"
              "2026-11-28T17:59:10.5250000Z Retrying in 26.953 seconds\n"
              "2026-11-28T17:59:37.5320000Z Run ./.github/actions/apt-archive-cache\n")
    DOWNLOAD = ("2026-11-28T17:57:27.3062231Z Getting action download info\n"
                "2026-11-28T17:57:27.6890943Z Download action repository 'oven-sh/setup-bun@0c5077e51419868618aeaa5fe8019c62421857d6'\n"
                "2026-11-28T17:58:03.5542644Z Download action repository 'actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1'\n")
    FAST = ("2026-11-28T18:20:01.1000000Z Getting action download info\n"
            "2026-11-28T18:20:01.4000000Z Download action repository 'actions/checkout@v4'\n")

    @staticmethod
    def w(a, b):
        return [("Set up job", S.T.ts(a), S.T.ts(b))]

    def test_the_100_s_timeout_and_a_36_s_download_silence_inside_a_setup_step_are_stalls(self):
        self.assertAlmostEqual(S.stall_seconds(self.FAILED, self.w("2026-11-28T17:57:30Z", "2026-11-28T17:59:37Z")), 100.0, places=0)
        self.assertAlmostEqual(S.stall_seconds(self.DOWNLOAD, self.w("2026-11-28T17:57:27Z", "2026-11-28T17:58:03Z")), 35.9, places=1)

    def test_a_fast_call_a_silence_outside_every_setup_step_and_19_9_s_are_not(self):
        self.assertEqual(S.stall_seconds(self.FAST, self.w("2026-11-28T18:20:01Z", "2026-11-28T18:20:30Z")), 0.0)
        self.assertEqual(S.stall_seconds(self.DOWNLOAD, self.w("2026-11-28T18:00:00Z", "2026-11-28T18:01:00Z")), 0.0, "a long test step's quiet is not a stall")
        quiet = self.FAST.replace("01.4000000Z", "21.0000000Z")
        self.assertEqual(S.stall_seconds(quiet, self.w("2026-11-28T18:20:01Z", "2026-11-28T18:20:30Z")), 0.0, "19.9 s is under 20")
        self.assertGreater(S.stall_seconds(self.FAST.replace("01.4000000Z", "22.2000000Z"), self.w("2026-11-28T18:20:01Z", "2026-11-28T18:20:30Z")), 20)

    def test_a_log_with_no_stamps_but_the_failure_line_is_a_stall(self):
        self.assertEqual(S.stall_seconds("Failed to resolve action download info. Error: timed out\n", []), 100.0)

    def test_setup_windows_are_the_slow_setup_steps(self):
        j = job(1, 1, "x", "r", steps=[step("Set up job", 0, 2), step("Run ./.github/actions/a", 2, 127), step("Run tests", 130, 300)])
        self.assertEqual([n for n, _, _ in S.setup_windows(j)], ["Run ./.github/actions/a"])


class Legs(unittest.TestCase):
    def test_a_rerun_attempts_copy_of_an_untouched_job_is_one_leg(self):
        # Nov 28: run 46173775942's shard 14 listed in attempts 1 to 4 under four ids, one runner and one start and end
        copies = [job(jid, 7, "unit-tests (14, superci-8cpu, 8)", "superci-id-8cpu-0053") for jid in (141067896724, 141068975549, 141069700847)]
        self.assertEqual([j["id"] for j in S.legs(copies)], [141067896724])

    def test_a_real_rerun_on_another_runner_or_time_is_its_own_leg_and_an_unstarted_job_is_none(self):
        a = job(1, 7, "t (1)", "superci-id-8cpu-1")
        b = job(2, 7, "t (1)", "superci-id-8cpu-2", start=400, end=700)
        never = dict(job(3, 7, "t (2)", "superci-id-8cpu-3"), runner_name=None)
        self.assertEqual([j["id"] for j in S.legs([a, b, never])], [1, 2])


class Region(unittest.TestCase):
    def test_the_record_of_the_same_run_name_and_runner_finishing_nearest_gives_the_region(self):
        j = job(1, 7, "t (1)", "superci-id-8cpu-1", end=300)
        recs = [{"run": 7, "name": "t (1)", "runner": "superci-id-8cpu-1", "finish_time": iso(T0 + 301), "region": "us-east-1"},
                {"run": 7, "name": "t (1)", "runner": "superci-id-8cpu-1", "finish_time": iso(T0 + 900), "region": "us-east-2"}]
        self.assertEqual(S.region_of(j, S.region_index(recs)), "us-east-1")

    def test_no_record_within_120_s_is_unknown(self):
        j = job(1, 7, "t (1)", "superci-id-8cpu-1", end=300)
        recs = [{"run": 7, "name": "t (1)", "runner": "superci-id-8cpu-1", "finish_time": iso(T0 + 500), "region": "us-east-1"}]
        self.assertEqual(S.region_of(j, S.region_index(recs)), "?")


def rows(superci_units, superci_stalled_runs, blacksmith_units, blacksmith_stalled_runs=0, legs=3, stalled_legs=1, family="unit-tests"):
    """Units of `legs` legs each; a stalled unit has `stalled_legs` stalled legs."""
    out = []
    for fleet, n, bad, first in (("superci", superci_units, superci_stalled_runs, 1000), ("blacksmith", blacksmith_units, blacksmith_stalled_runs, 2000)):
        for u in range(n):
            for leg in range(legs):
                out.append((first + u, family, fleet, "us-east-1" if fleet == "superci" else "", u < bad and leg < stalled_legs))
    return out


class Decision(unittest.TestCase):
    def test_three_stalled_runs_of_forty_against_none_of_a_hundred_pass_at_p_0_022_and_a_fourth_fails(self):
        # Nov 28's shape: at the gate's false-rollback rate (0.01), counted by run, three stalled runs are not yet clearly worse; four are
        verdict, p, sk, sn, bk, bn, fams = S.decision(rows(40, 3, 100))
        self.assertEqual((verdict, sk, sn, bk, bn, fams), ("PASS", 3, 40, 0, 100, ["unit-tests"]))
        self.assertAlmostEqual(p, 0.0221, places=4)
        verdict, p, *_ = S.decision(rows(40, 4, 100))
        self.assertEqual(verdict, "FAIL", p)
        self.assertLess(p, 0.01)

    def test_one_run_whose_legs_all_stalled_does_not_decide_it(self):
        verdict, p, sk, *_ = S.decision(rows(12, 1, 12, legs=28, stalled_legs=28))
        self.assertEqual((verdict, sk), ("PASS", 1), "a run's legs stall together: one unit")

    def test_the_same_rate_on_both_fleets_passes(self):
        self.assertEqual(S.decision(rows(40, 2, 100, 5))[0], "PASS")

    def test_under_10_units_a_fleet_is_noise(self):
        self.assertEqual(S.decision(rows(9, 3, 100))[0], "NOISE")

    def test_a_family_on_one_fleet_only_is_left_out(self):
        only = [(1, "test-go", "superci", "us-east-1", True)] * 3
        verdict, p, sk, sn, bk, bn, fams = S.decision(rows(40, 0, 100) + only)
        self.assertEqual((fams, sk, sn), (["unit-tests"], 0, 40))


class Tally(unittest.TestCase):
    def test_legs_and_runs_per_region_and_unread_logs_are_counted(self):
        t = S.tally([(1, "u", "superci", "us-east-1", True), (1, "u", "superci", "us-east-1", False), (2, "u", "superci", "us-east-2", None),
                     (3, "u", "blacksmith", "", False)])
        e1 = t["superci us-east-1"]
        self.assertEqual((e1["legs"], e1["stalled"], len(e1["runs"]), len(e1["stalled_runs"])), (2, 1, 1, 1))
        self.assertEqual((t["superci us-east-2"]["unread"], t["blacksmith"]["legs"]), (1, 1))


def stamp(t):
    """A log line's stamp, t seconds after T0 (a whole-second T0), with the runner's 7 fraction digits."""
    sec = int(t)
    return iso(T0 + sec)[:-1] + f".{int(round((t - sec) * 1e7)):07d}Z"


def log(*lines):
    return "".join(f"{stamp(t)} {text}\n" for t, text in lines)


class GithubWindows(unittest.TestCase):
    def test_set_up_job_and_every_checkout_step_over_5_s_are_the_windows(self):
        j = job(1, 1, "x", "r", steps=[step("Set up job", 0, 6), step("Run actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", 6, 11),
                                       step("Run ./.github/actions/bun-install", 17, 40), step("Run tests", 60, 300)])
        self.assertEqual([(k, round(b - a)) for k, a, b in S.gh_windows(j)], [("setup", 6), ("checkout", 11)])

    def test_5_s_or_less_is_not_a_window_and_neither_is_a_step_that_does_real_work(self):
        j = job(1, 1, "x", "r", steps=[step("Set up job", 0, 5), step("Run actions/checkout@v4", 5, 2), step("Run bun install", 7, 90),
                                       step("Run ./.github/actions/bun-install", 100, 90), step("Run actions/setup-node@v4", 200, 30)])
        self.assertEqual(S.gh_windows(j), [])


class GithubEvents(unittest.TestCase):
    CHECKOUT = [step("Set up job", 0, 2), step("Run actions/checkout@v4", 2, 12), step("Run bun install", 14, 60)]

    def events(self, lines, steps=None):
        return S.gh_events(log(*lines), S.gh_steps(job(1, 1, "x", "r", steps=steps or self.CHECKOUT)))

    def test_a_silence_over_5_s_inside_checkout_is_one_event_of_its_kind(self):
        ev = self.events([(2, "Run actions/checkout@v4"), (2.5, "[command]/usr/bin/git -c protocol.version=2 fetch --no-tags"), (7.6, "From http://192.168.127.1:1054/x"),
                          (9, "x"), (13.9, "HEAD is now at abc")])
        self.assertEqual([(k, round(s, 1)) for k, s, _ in ev], [("checkout", 5.1)])

    def test_4_9_s_and_exactly_5_s_are_not_events(self):
        self.assertEqual(self.events([(2, "Run actions/checkout@v4"), (6.9, "a"), (11, "b"), (13.9, "c")]), [])
        self.assertEqual(self.events([(2, "Run actions/checkout@v4"), (7.0, "a"), (11, "b"), (13.9, "c")]), [])

    def test_a_long_silence_inside_bun_install_is_not_an_event(self):
        self.assertEqual(self.events([(2, "Run actions/checkout@v4"), (3, "a"), (7, "b"), (10, "c"), (13.9, "d"), (14.1, "Run bun install"), (80, "done")]), [],
                         "the quiet that opens bun install, a second after the checkout ends, is bun install's")

    def test_set_up_job_counts_as_its_own_kind_and_a_silence_is_told_by_the_line_before_it(self):
        ev = self.events([(0.2, "Getting action download info"), (11.5, "Download action repository 'actions/checkout@v4'"), (13.0, "x")],
                         steps=[step("Set up job", 0, 14)])
        self.assertEqual([(k, round(s, 1), c) for k, s, c in ev], [("setup", 11.3, "download-info")])
        ev = self.events([(2, "[command]/usr/bin/git checkout --progress --force refs/remotes/pull/1/merge"), (8, "Updating files:  29%"), (13, "done")])
        self.assertEqual([c for _, _, c in ev], ["git-local"])

    def test_blacksmiths_zero_length_steps_that_start_with_checkout_do_not_take_its_silence(self):
        # Nov 29, job 141095757408: "Set up job" 1-1 s, "Set up runner" 1-1 s, checkout 1-13 s; the 9.1 s after git fetch is checkout's
        steps = [step("Set up job", 1, 0), step("Set up runner", 1, 0), step("Run actions/checkout@v4", 1, 12), step("Run bun install", 13, 60)]
        ev = self.events([(1, "Run actions/checkout@v4"), (2, "git fetch"), (11.1, "From x"), (13, "x")], steps=steps)
        self.assertEqual([(k, round(s, 1)) for k, s, _ in ev], [("checkout", 9.1)])
        steps = [step("Set up runner", 1, 0), step("Run actions/checkout@v4", 1, 12), step("Run bun install", 13, 60)]
        self.assertEqual([k for k, _, _ in self.events([(1, "Run actions/checkout@v4"), (2, "git fetch"), (11.1, "From x"), (13, "x")], steps=steps)], ["checkout"])

    def test_a_log_with_no_stamps_but_the_failure_line_is_one_setup_event(self):
        self.assertEqual([k for k, _, _ in S.gh_events("Failed to resolve action download info. Error: timed out\n", [])], ["setup"])


def five_job(jid, run, name, runner, steps=None, **kw):
    return job(jid, run, name, runner, steps=steps or [step("Set up job", 0, 2), step("Run actions/checkout@v4", 2, 12)], **kw)


SLOW = log((2, "Run actions/checkout@v4"), (2.5, "git fetch"), (8.0, "From x"), (10, "y"), (13.9, "done"))
QUICK = log((2, "Run actions/checkout@v4"), (2.5, "git fetch"), (4.0, "From x"), (7, "y"), (10, "z"), (13.9, "done"))


def events_from(logs):
    return lambda j, windows: S.gh_events(logs[j["id"]], S.gh_steps(j))


class FiveRows(unittest.TestCase):
    def test_a_rerun_attempts_copy_of_a_job_is_one_leg_and_one_event(self):
        copies = [five_job(jid, 7, "unit-tests (14, superci-8cpu, 8)", "superci-id-8cpu-0053") for jid in (11, 12, 13)]
        rows = S.five_rows(copies, {}, events_from({11: SLOW, 12: SLOW, 13: SLOW}))
        t = S.tally5(rows)["superci ?"]
        self.assertEqual((t["legs"], t["evented"], t["events"]), (1, 1, 1))

    def test_each_leg_lands_in_its_machines_region_and_unmatched_superci_is_question_mark(self):
        a, b, c, d = (five_job(1, 7, "t (1)", "superci-id-8cpu-1", end=300), five_job(2, 7, "t (2)", "superci-id-8cpu-2", end=300),
                      five_job(3, 7, "t (3)", "superci-id-8cpu-3", end=300), five_job(4, 7, "t (4)", "blacksmith-4vcpu-ubuntu-2404-x"))
        recs = [{"run": 7, "name": "t (1)", "runner": "superci-id-8cpu-1", "finish_time": iso(T0 + 300), "region": "us-east-1"},
                {"run": 7, "name": "t (2)", "runner": "superci-id-8cpu-2", "finish_time": iso(T0 + 300), "region": "us-east-2"}]
        rows = S.five_rows([a, b, c, d], S.region_index(recs), events_from({1: SLOW, 2: QUICK, 3: SLOW, 4: SLOW}))
        t = S.tally5(rows)
        self.assertEqual({k: (v["legs"], v["evented"], v["events"]) for k, v in t.items()},
                         {"superci us-east-1": (1, 1, 1), "superci us-east-2": (1, 0, 0), "superci ?": (1, 1, 1), "blacksmith": (1, 1, 1)})
        self.assertEqual(t["superci us-east-1"]["by_kind"], {"checkout": 1})

    def test_events_after_a_local_git_call_are_counted_and_said_apart(self):
        # Nov 28, job 141127532630: 19.9 s after `git checkout --progress` is the runner's disk, not GitHub; it still counts, and the line says how many
        local = log((2, "Run actions/checkout@v4"), (2.5, "[command]/usr/bin/git checkout --progress --force refs/remotes/pull/1/merge"), (12.5, "Updating files: 29%"),
                    (13.9, "done"))
        rows = S.five_rows([five_job(1, 7, "t", "blacksmith-4vcpu-ubuntu-2404-x"), five_job(2, 8, "t", "blacksmith-4vcpu-ubuntu-2404-y")], {}, events_from({1: local, 2: SLOW}))
        t = S.tally5(rows)
        self.assertEqual((t["blacksmith"]["events"], t["blacksmith"]["by_class"]), (2, {"git-local": 1, "git-network": 1}))
        self.assertIn("1 after a local git call", S.line5(T0, T0, t, rows))

    def test_blacksmith_macos_is_not_blacksmith_linux(self):
        mac = dict(five_job(1, 7, "t", "blacksmith-6vcpu-macos-15-x"), labels=["blacksmith-6vcpu-macos-15"])
        self.assertEqual(S.five_rows([mac], {}, events_from({1: SLOW})), [])

    def test_a_leg_with_no_slow_github_step_reads_no_log(self):
        quiet = five_job(1, 7, "t", "blacksmith-4vcpu-ubuntu-2404-x", steps=[step("Set up job", 0, 2), step("Run tests", 2, 100)])
        rows = S.five_rows([quiet], {}, lambda j, w: self.fail("read a log"))
        self.assertEqual(S.tally5(rows)["blacksmith"]["legs"], 1)

    def test_an_unread_log_is_counted_apart_and_is_not_an_event(self):
        rows = S.five_rows([five_job(1, 7, "t", "blacksmith-4vcpu-ubuntu-2404-x")], {}, lambda j, w: None)
        b = S.tally5(rows)["blacksmith"]
        self.assertEqual((b["legs"], b["evented"], b["unread"]), (1, 0, 1))


def five_units(a_units, a_bad, b_units, b_bad, a="superci us-east-1", b="blacksmith", family="unit-tests"):
    """One leg a unit (a run each); the first `bad` units of a bucket have one event."""
    out = []
    for bucket_, n, bad, first in ((a, a_units, a_bad, 1000), (b, b_units, b_bad, 2000)):
        fleet, _, region = bucket_.partition(" ")
        for u in range(n):
            out.append((first + u, family, fleet, region, [("checkout", 6.0, "git-network")] if u < bad else []))
    return out


class Decision5(unittest.TestCase):
    def test_a_region_is_compared_with_blacksmith_by_run_units(self):
        verdict, p, ak, an, bk, bn, fams = S.decision5(five_units(40, 8, 100, 2), "superci us-east-1", "blacksmith")
        self.assertEqual((verdict, ak, an, bk, bn, fams), ("FAIL", 8, 40, 2, 100, ["unit-tests"]))
        self.assertLess(p, 0.01)

    def test_the_same_rate_passes_and_under_10_units_is_noise(self):
        self.assertEqual(S.decision5(five_units(40, 4, 100, 10), "superci us-east-1", "blacksmith")[0], "PASS")
        self.assertEqual(S.decision5(five_units(9, 5, 100, 0), "superci us-east-1", "blacksmith")[0], "NOISE")

    def test_one_run_whose_legs_all_have_an_event_is_one_unit(self):
        rows = [(1, "u", "superci", "us-east-1", [("setup", 9.0, "other")]) for _ in range(28)]
        rows += [(100 + i, "u", "superci", "us-east-1", []) for i in range(11)] + [(200 + i, "u", "blacksmith", "", []) for i in range(12)]
        verdict, p, ak, an, *_ = S.decision5(rows, "superci us-east-1", "blacksmith")
        self.assertEqual((verdict, ak, an), ("PASS", 1, 12))

    def test_us_east_1_against_us_east_2_is_one_sided_and_leaves_out_other_families(self):
        rows = five_units(40, 8, 100, 1, a="superci us-east-1", b="superci us-east-2") + [(9, "test-go", "superci", "us-east-1", [("setup", 9.0, "other")])] * 3
        verdict, p, ak, an, bk, bn, fams = S.decision5(rows, "superci us-east-1", "superci us-east-2")
        self.assertEqual((verdict, ak, an, bk, bn, fams), ("FAIL", 8, 40, 1, 100, ["unit-tests"]))
        self.assertEqual(S.decision5(rows, "superci us-east-2", "superci us-east-1")[0], "PASS", "the test asks whether the first is worse")


class Budget(unittest.TestCase):
    def test_reads_stop_under_the_floor_and_the_budget_is_asked_again_every_50_calls(self):
        gh = S.GitHub.__new__(S.GitHub)
        gh.calls, gh.checked_at, gh.left = 100, 100, 1600
        asked = []
        gh.remaining = lambda: asked.append(1) or 1499
        self.assertTrue(gh.can_read())
        self.assertEqual(asked, [])
        gh.calls = 150
        self.assertFalse(gh.can_read())
        self.assertEqual(len(asked), 1)
        gh.calls = 160
        self.assertFalse(gh.can_read())
        self.assertEqual(len(asked), 1)


class Guard(unittest.TestCase):
    """GitHub.guarded(): every call on AUTH in the process is counted, the budget is asked before the first and every 50, and none is made under the floor."""

    def make(self, left):
        calls, asked = [], []
        auth = types.SimpleNamespace()
        def gh(args, exception=None, scope="actions"):
            if args[:2] == ["api", "rate_limit"]:
                asked.append(1)
                return types.SimpleNamespace(returncode=0, stdout=f"{left[0]}\n", stderr="")
            calls.append(args)
            return types.SimpleNamespace(returncode=0, stdout="{}", stderr="")
        auth.gh = gh
        with tempfile.TemporaryDirectory() as d:
            g = S.GitHub(d, auth=auth)
        return g, auth, calls, asked

    def test_reads_go_on_above_the_floor_and_the_budget_is_asked_first_and_every_50(self):
        left = [5000]
        g, auth, calls, asked = self.make(left)
        with g.guarded():
            for _ in range(120):
                auth.gh(["api", "x"])
        self.assertEqual((len(calls), len(asked)), (120, 3), "asked at call 0, 50 and 100")
        self.assertEqual(g.calls, 120)

    def test_a_read_under_the_floor_raises_read_floor_and_is_not_made(self):
        left = [1499]
        g, auth, calls, asked = self.make(left)
        with self.assertRaises(S.ReadFloor) as e, g.guarded():
            auth.gh(["api", "x"])
        self.assertEqual(calls, [])
        self.assertIn("1499 GitHub reads left", str(e.exception))
        self.assertFalse(isinstance(e.exception, (Exception, SystemExit)), "nothing in the gate can swallow it")

    def test_the_floor_found_at_the_50th_call_stops_the_51st(self):
        left = [1600]
        g, auth, calls, asked = self.make(left)
        with g.guarded():
            for _ in range(50):
                auth.gh(["api", "x"])
            left[0] = 1400
            with self.assertRaises(S.ReadFloor):
                auth.gh(["api", "x"])
        self.assertEqual(len(calls), 50)

    def test_the_guard_is_taken_off_after_the_block(self):
        left = [1400]
        g, auth, calls, asked = self.make(left)
        plain = auth.gh
        with self.assertRaises(S.ReadFloor), g.guarded():
            auth.gh(["api", "x"])
        self.assertIs(auth.gh, plain)
        auth.gh(["api", "x"])
        self.assertEqual(len(calls), 1, "outside the block the call is the caller's own")


def stall_units(region_units, region_bad, b_units, b_bad, region="us-east-1", family="mind-snapshot"):
    """20 s rule rows: one leg a unit; the first `bad` units stalled."""
    out = [(1000 + u, family, "superci", region, u < region_bad) for u in range(region_units)]
    return out + [(2000 + u, family, "blacksmith", "", u < b_bad) for u in range(b_units)]


class RegionDecision(unittest.TestCase):
    def test_each_region_is_judged_against_blacksmith_alone(self):
        rows = stall_units(40, 8, 100, 2) + [(3000 + u, "mind-snapshot", "superci", "us-east-2", False) for u in range(30)]
        east1 = S.bucket_decision(rows, "superci us-east-1", "blacksmith")
        east2 = S.bucket_decision(rows, "superci us-east-2", "blacksmith")
        self.assertEqual((east1[0], east1[2], east1[3]), ("FAIL", 8, 40))
        self.assertEqual((east2[0], east2[2], east2[3]), ("PASS", 0, 30))
        line = S.region_line(rows)
        self.assertIn("us-east-1 8/40 vs blacksmith 2/100 units", line)
        self.assertIn("us-east-2 0/30 vs blacksmith 2/100 units", line)

    def test_an_unread_log_is_not_a_stall_and_one_stalled_unit_never_fails(self):
        rows = stall_units(12, 1, 100, 0) + [(5000, "mind-snapshot", "superci", "us-east-1", None)]
        verdict, p, ak, an, *_ = S.bucket_decision(rows, "superci us-east-1", "blacksmith")
        self.assertEqual((verdict, ak, an), ("PASS", 1, 13))

    def test_a_region_with_under_10_units_is_noise(self):
        self.assertEqual(S.bucket_decision(stall_units(9, 5, 100, 0), "superci us-east-1", "blacksmith")[0], "NOISE")
        self.assertEqual(S.bucket_decision(stall_units(40, 0, 100, 0), "superci us-east-2", "blacksmith")[0], "NOISE", "no leg there")


class FakeClient:
    """timeline.GitHub's surface collect() reads through: runs (gate.runs_of's calls), jobs of a run, logs."""

    def __init__(self, runs, jobs, logs):
        self.runs_, self.jobs_, self.logs_, self.reads = runs, jobs, logs, []
        self.calls = 0

    def api(self, path, keep=True, raw=False):
        self.calls += 1
        self.reads.append(path)
        if "/logs" in path:
            jid = int(path.split("/")[2])
            if jid not in self.logs_:
                raise SystemExit(f"gh api {path}: HTTP 404")
            return self.logs_[jid]
        if "per_page=1&" in path or path.endswith("per_page=1"):
            return {"total_count": len(self.runs_)}
        return {"workflow_runs": self.runs_}

    def run_jobs(self, run_id, attempts="latest", fresh=False):
        return self.jobs_[run_id]


class Collect(unittest.TestCase):
    STALL = StallSeconds.FAILED

    def round(self, state, logs=None):
        a = dict(job(11, 1, "mind-snapshot", "superci-id-4cpu-1", steps=[step("Set up job", 0, 127)]), started_at=iso(T0 + 10))
        b = dict(job(12, 2, "mind-snapshot", "blacksmith-4vcpu-ubuntu-2404-x", steps=[step("Set up job", 0, 2)]), started_at=iso(T0 + 10))
        a["steps"] = [{"name": "Set up job", "started_at": "2026-11-28T17:57:30Z", "completed_at": "2026-11-28T17:59:37Z"}]
        runs = [{"id": 1, "status": "completed", "created_at": iso(T0)}, {"id": 2, "status": "completed", "created_at": iso(T0)},
                {"id": 3, "status": "in_progress", "created_at": iso(T0)}]
        client = FakeClient(runs, {1: [a], 2: [b], 3: []}, {11: self.STALL} if logs is None else logs)
        gh = S.GitHub.__new__(S.GitHub)
        gh.client, gh.calls = client, 0
        rec = {"run": 1, "name": "mind-snapshot", "runner": "superci-id-4cpu-1", "finish_time": iso(T0 + 300), "region": "us-east-2"}
        saved = S.T.insights
        S.T.insights = lambda *args, **kw: [{"@message": json.dumps(rec)}]
        try:
            return S.collect(gh, "ci-runners", T0, T0 + 3600, state=state), client
        finally:
            S.T.insights = saved

    def test_a_round_reads_completed_runs_places_each_leg_and_keeps_its_verdict(self):
        with tempfile.TemporaryDirectory() as d:
            r, client = self.round(d)
            self.assertEqual(sorted(r.rows), [(1, "mind-snapshot", "superci", "us-east-2", True), (2, "mind-snapshot", "blacksmith", "", False)])
            self.assertEqual(r.read, 1)
            self.assertEqual(sum("/logs" in p for p in client.reads), 1, "only the leg with a slow setup step has its log read")
            again, client2 = self.round(d)
            self.assertEqual(sum("/logs" in p for p in client2.reads), 0, "its verdict is kept in --state")
            self.assertEqual(again.rows, r.rows)

    def test_a_log_github_no_longer_serves_is_unread(self):
        with tempfile.TemporaryDirectory() as d:
            r, _ = self.round(d, logs={})
            self.assertIn((1, "mind-snapshot", "superci", "us-east-2", None), r.rows)


if __name__ == "__main__":
    unittest.main()
