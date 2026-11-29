#!/usr/bin/env python3
"""ready.py's gates on fixture data, each PASS and FAIL, the verdict and the exit code. No GitHub, no AWS: python3 -I test_ready.py."""
import collections
import contextlib
import io
import json
import math
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ready as R  # noqa: E402

G, T, SR = R.G, R.T, R.SR
# Read with a fallback, so that a test against a ready.py without them fails at an assertion, not at an AttributeError.
FAILURES_ROW, INFO = getattr(R, "FAILURES_ROW", "failures (superci)"), getattr(R, "INFO", "INFO")
NOW = T.ts("2026-11-29T04:00:00Z")


def leg(jid, run, fleet, wall, queue, name="mind-snapshot", size="4cpu", ok=True, cancelled=False):
    return G.Obs(job_id=jid, run_id=run, sha="s", branch="pr", fleet=fleet, ok=ok, queue=queue, wall=wall, cancelled=cancelled, name=name, size=size)


def legs(fleet, runs, wall, queue, first, size="4cpu", shards=1):
    return [leg(first + 100 * r + i, first + r, fleet, wall, queue, name=f"mind-snapshot ({i})", size=size) for r in range(runs) for i in range(shards)]


def row(name, status, value="v", note=""):
    return G.Row(name, value, "th", status, note)


class Keys(unittest.TestCase):
    def test_keys_are_superci_jobs_entries(self):
        self.assertEqual(R.parse_keys("test-go, mind-snapshot@50,verify-tools@50"), ["test-go", "mind-snapshot@50", "verify-tools@50"])
        for bad in ("unit-tests@33", "unit-tests@", "@50", ""):
            with self.assertRaises(SystemExit):
                R.parse_keys(bad)

    def test_a_window_is_since_and_an_optional_until_after_it(self):
        self.assertEqual(R.parse_window("2026-11-28T23:21:47Z..2026-11-29T02:53:22Z"), (T.ts("2026-11-28T23:21:47Z"), T.ts("2026-11-29T02:53:22Z")))
        self.assertEqual(R.parse_window("2026-11-28T23:21:47Z"), (T.ts("2026-11-28T23:21:47Z"), None))
        for bad in ("2026-11-29T02:53:22Z..2026-11-28T23:21:47Z", "yesterday"):
            with self.assertRaises(SystemExit):
                R.parse_window(bad)

    def test_a_key_takes_its_own_window_else_the_common_one_and_the_plane_is_their_union(self):
        w = R.windows_of(["a", "b@50", "c"], {"a": (100.0, 200.0)}, 150.0, None)
        self.assertEqual(w, {"a": (100.0, 200.0), "b@50": (150.0, None), "c": (150.0, None)})
        self.assertEqual(R.plane_window(w, 1000.0), (100.0, 1000.0))
        self.assertEqual(R.windows_of(["a"], {}, None, None), {}, "no window: its gates FAIL")


class E2E(unittest.TestCase):
    def run_(self, rows, key="mind-snapshot@50"):
        return R.KeyRun(key, rows=rows, S=legs("superci", 12, 50, 2, 1000), B=legs("blacksmith", 12, 50, 2, 5000))

    def test_a_split_key_passes_only_where_the_gate_row_passes(self):
        gates = R.e2e_gates(self.run_([row(G.E2E_ROW, G.PASS, "1.02x"), row(G.E2E_TAIL_ROW, G.PASS, "1.04x")]))
        self.assertEqual([(g.gate, g.status, g.value) for g in gates], [("e2e median", R.PASS, "1.02x"), ("e2e tail", R.PASS, "1.04x")])
        self.assertEqual(gates[0].n, "12 superci / 12 Blacksmith runs")

    def test_a_gate_fail_and_a_gate_noise_both_fail_and_say_which(self):
        gates = R.e2e_gates(self.run_([row(G.E2E_ROW, G.FAIL, note="slower on 4cpu"), row(G.E2E_TAIL_ROW, G.NOISE, note="not enough runs yet")]))
        self.assertEqual([g.status for g in gates], [R.FAIL, R.FAIL])
        self.assertIn("the gate FAILs it: slower on 4cpu", gates[0].note)
        self.assertIn("not judged: not enough runs yet", gates[1].note)

    def test_a_plain_key_is_judged_by_the_same_functions_over_its_two_windows(self):
        S = [leg(1000 + 100 * r + i, 1000 + r, "superci", 50, 1, name=f"test-go ({i})") for r in range(12) for i in range(10)]
        B = [leg(5000 + 100 * r + i, 5000 + r, "blacksmith", 50, 1, name=f"test-go ({i})") for r in range(12) for i in range(10)]
        run = R.KeyRun("test-go", rows=[row("wall p50", G.PASS)], S=S, B=B, ceiling=130.0)
        gates = R.e2e_gates(run)
        self.assertEqual([g.status for g in gates], [R.PASS, R.PASS], "equal legs, 12 a shard a half: both judged, both pass")
        self.assertIn("not a split", gates[0].note)
        # a run-permutation test needs a spread between runs to reject: with every wall the same, any draw that keeps most of superci's runs ties
        spread = lambda fleet, first, wall: [leg(first + 100 * r + i, first + r, fleet, wall + 3 * (r % 5) + i, 1, name=f"test-go ({i})") for r in range(12) for i in range(10)]
        slow = R.KeyRun("test-go", rows=[], S=spread("superci", 1000, 80), B=spread("blacksmith", 5000, 50), ceiling=130.0)
        self.assertEqual([g.status for g in R.e2e_gates(slow)], [R.FAIL, R.FAIL], "1.6x end to end")

    def test_a_one_shard_split_key_is_judged_from_its_own_two_halves(self):
        # test-go@50: one unsharded leg a run, 10 runs a half. Its floor is its own shard count (1), so the gate's split rows judge it, and ready reads them.
        def one(fleet, first, wall):
            return [leg(first + r, first + r, fleet, wall * (1 + 0.004 * ((r * 7) % 5)), 5.0, name="test-go", size="4cpu") for r in range(G.MIN_SHARD_RUNS)]
        S, B = one("superci", 1000, 300.0), one("blacksmith", 5000, 300.0)
        run = R.KeyRun("test-go@50", rows=G.evaluate_job(S, B, 600.0, [0.5] * 10, split=True), S=S, B=B, ceiling=600.0)
        gates = R.e2e_gates(run)
        self.assertEqual([(g.gate, g.status) for g in gates], [("e2e median", R.PASS), ("e2e tail", R.PASS)], [g.note for g in gates])
        self.assertNotIn("not a split", gates[0].note, "its own halves, not a Blacksmith baseline")
        self.assertEqual(gates[0].n, "10 superci / 10 Blacksmith runs")

    def test_a_key_whose_gate_did_not_run_fails_both_and_says_why(self):
        gates = R.e2e_gates(R.KeyRun("verify-tools@50", error="the gate stopped at the GitHub read floor"))
        self.assertEqual([(g.status, g.note) for g in gates], [(R.FAIL, "not read: the gate stopped at the GitHub read floor")] * 2)


class Stalls(unittest.TestCase):
    def test_each_region_passes_or_fails_on_its_own_decision_and_noise_fails(self):
        d = {"us-east-1": ("FAIL", 0.002, 8, 40, 2, 100, ["mind-snapshot"]), "us-east-2": ("PASS", 0.6, 1, 30, 2, 100, ["mind-snapshot"]),
             "us-west-2": ("NOISE", 1.0, 0, 3, 2, 100, [])}
        g = {x.scope: x for x in R.stall_gates(d, ("us-east-1", "us-east-2", "us-west-2"))}
        self.assertEqual(g["region us-east-1"].status, R.FAIL)
        self.assertIn("8/40 superci units stalled vs Blacksmith 2/100, p 0.002", g["region us-east-1"].value)
        self.assertEqual(g["region us-east-2"].status, R.PASS)
        self.assertEqual(g["region us-west-2"].status, R.FAIL)
        self.assertIn("not judged", g["region us-west-2"].note)


class Fallbacks(unittest.TestCase):
    def test_at_most_a_tenth_of_draws_pass(self):
        self.assertEqual(R.fallback_gate("4cpu", 10, 90).status, R.PASS)
        g = R.fallback_gate("4cpu", 11, 89)
        self.assertEqual((g.status, g.value), (R.FAIL, "11 of 100 draws = 11.0%"))

    def test_under_10_draws_is_not_judged(self):
        g = R.fallback_gate("8cpu", 0, 9)
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("not judged", g.note)


class Queue(unittest.TestCase):
    def test_superci_p90_within_blacksmith_p90_plus_3_s_passes(self):
        runs = [R.KeyRun("a@50", S=legs("superci", 20, 50, 7.0, 1000), B=legs("blacksmith", 20, 50, 5.0, 5000))]
        g = R.queue_gate("4cpu", runs)
        self.assertEqual((g.status, g.value), (R.PASS, "7.0 s"))

    def test_over_it_fails_and_legs_of_another_size_do_not_count(self):
        runs = [R.KeyRun("a@50", S=legs("superci", 20, 50, 8.5, 1000) + legs("superci", 20, 50, 1.0, 3000, size="8cpu"), B=legs("blacksmith", 20, 50, 5.0, 5000))]
        g = R.queue_gate("4cpu", runs)
        self.assertEqual((g.status, g.value), (R.FAIL, "8.5 s"))
        self.assertIn("Blacksmith p90 5.0 + 3 s = 8.0 s", g.threshold)

    def test_under_20_runs_a_side_or_no_legs_is_not_judged(self):
        g = R.queue_gate("4cpu", [R.KeyRun("a@50", S=legs("superci", 19, 50, 1.0, 1000), B=legs("blacksmith", 20, 50, 5.0, 5000))])
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("not judged: under 20 runs", g.note)
        self.assertIn("no superci leg of 8cpu", R.queue_gate("8cpu", [R.KeyRun("a@50")]).note)


class Reserve(unittest.TestCase):
    def test_the_need_is_the_most_draws_not_yet_replaced_plus_one(self):
        self.assertEqual(R.wave_need({100: 10}), (11, 100), "a minute's 10 draws are all out until the lag's first minute")
        need, at = R.wave_need({100: 10, 101: 10, 102: 10, 103: 10})
        # at 103: 10 x (1 - 0.31) from 100, then 10 + 10 + 10 still out
        self.assertEqual((need, at), (math_ceil(30 + 10 * 0.69) + 1, 103))
        self.assertEqual(R.wave_need({}), (1, None))
        self.assertEqual(R.wave_need({100: 10, 200: 1}), (11, 100), "a draw 8 minutes on is back")

    def test_drawable_at_or_over_the_larger_need_passes(self):
        self.assertEqual(R.reserve_gate("4cpu", 262, 100, 1, 3).status, R.PASS, "the measured 262 is the need")
        g = R.reserve_gate("4cpu", 261, 100, 1, 3)
        self.assertEqual((g.status, g.threshold), (R.FAIL, ">= the wave need 262"))
        self.assertEqual(R.reserve_gate("4cpu", 280, 300, 1, 3).status, R.FAIL, "a derived need over the measured one wins")
        self.assertEqual(R.reserve_gate("8cpu", 120, 120, 1, 3).status, R.PASS, "8cpu has no measured need: the derived one")

    def test_no_drawable_point_is_not_read(self):
        g = R.reserve_gate("8cpu", None, 50, 1, 3)
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("no DrawableMachines", g.note)


def math_ceil(x):
    import math
    return math.ceil(x)


def gh_leg(jid, start, end, labels=("blacksmith-4vcpu-ubuntu-2404",)):
    return {"id": jid, "started_at": T.iso(NOW + start), "completed_at": T.iso(NOW + end), "labels": list(labels)}


class Quota(unittest.TestCase):
    def test_peak_concurrency(self):
        self.assertEqual(R.peak_concurrent([gh_leg(1, 0, 10), gh_leg(2, 5, 15), gh_leg(3, 10, 20), gh_leg(4, 30, 40)]), 2, "one ends as another starts")

    def test_a_split_key_adds_its_blacksmith_half_at_once_and_a_plain_key_nothing(self):
        B = [leg(1, 10, "blacksmith", 50, 1), leg(2, 11, "blacksmith", 50, 1), leg(3, 12, "blacksmith", 50, 1, size="8cpu")]
        run = R.KeyRun("mind-snapshot@50", B=B, jobs={1: gh_leg(1, 0, 60), 2: gh_leg(2, 30, 90), 3: gh_leg(3, 0, 60)})
        self.assertEqual(R.key_added_vcpus(run), (2 * 4 + 8, "2 4cpu legs at once, 1 8cpu legs at once"))
        self.assertEqual(R.key_added_vcpus(R.KeyRun("test-go", B=B, jobs=run.jobs))[0], 0)

    def test_peak_plus_keys_within_the_quota_passes(self):
        self.assertEqual(R.quota_gate("us-east-2", 4000, 3600, 400, "x").status, R.PASS)
        g = R.quota_gate("us-east-2", 4000, 3601, 400, "x")
        self.assertEqual((g.status, g.value), (R.FAIL, "peak 3601 + keys 400 = 4001 of 4000 vCPU (L-1216C47A)"))
        self.assertIn("not read: the quota", R.quota_gate("us-east-1", None, 10, 0, "x").note)


def state(observed=30, ticked=40, done=True, nocheck=0, probe=True, observe_error=None, cap_check="read", cap_proof="ok", proof_age=600, cap_rollback=False):
    return {"cap_check": None if cap_check is None else {"capped": False, "stopped": [], "error": None if cap_check == "read" else "http://localhost:8080/state: ConnectionRefusedError"},
            "cap_proof": None if cap_proof is None else {"at": T.iso(NOW - proof_age), "ok": cap_proof == "ok", "keys": ["test-go"],
                                                         "text": "DRY RUN: would roll back test-go (test-go): the listener's /state: spend.capped (...)" if cap_proof == "ok" else "exit 1: SUPERCI_JOBS unread"},
            "cap_rollback": {"at": T.iso(NOW - 86400), "keys": ["test-go"]} if cap_rollback else None,
            "jobs": {"at": T.iso(NOW - observed), "value": ["test-go"]}, "observe_error": observe_error,
            "ticked": {"at": T.iso(NOW - ticked), "done": T.iso(NOW - ticked + 5) if done else None},
            "probe": {"ok": probe, "text": "account 243891825325" if probe else "gh --version: not found"},
            "keys": {"test-go": {"listed": True, "nocheck": nocheck}, "unit-tests": {"listed": False, "nocheck": 7}}}


class Canary(unittest.TestCase):
    def test_no_state_is_canary_not_on_the_host(self):
        g = R.canary_gate(None, NOW, "s3://superci-pull-243891825325/canary-state/state.json does not exist")
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("canary not on the host", g.note)

    def test_a_fresh_observe_and_tick_with_no_streak_passes(self):
        g = R.canary_gate(state(), NOW, "s3://x")
        self.assertEqual(g.status, R.PASS, g.note)
        self.assertIn("timers inferred", g.note)
        on_host = R.canary_gate(state(), NOW, R.CANARY_FILE, {u: "active" for u in R.CANARY_TIMERS})
        self.assertEqual(on_host.status, R.PASS, on_host.note)

    def test_a_listed_keys_no_check_streak_fails_an_unlisted_ones_does_not(self):
        g = R.canary_gate(state(nocheck=1), NOW, "s3://x")
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("ticks with no check: test-go (1)", g.note)
        self.assertNotIn("unit-tests", g.note)

    def test_a_stale_observe_or_tick_an_inactive_timer_or_a_failed_probe_fails(self):
        for s, why in ((state(observed=200), "observe last read"), (state(ticked=200), "the last tick began"), (state(probe=False), "the probe failed"),
                       (state(observe_error={"why": "no token"}), "observe failing")):
            g = R.canary_gate(s, NOW, "s3://x")
            self.assertEqual(g.status, R.FAIL, why)
            self.assertIn(why, g.note)
        g = R.canary_gate(state(), NOW, R.CANARY_FILE, {"superci-canary.timer": "inactive", "superci-canary-observe.timer": "active"})
        self.assertIn("superci-canary.timer is inactive", g.note)

    def test_a_tick_running_a_long_check_is_fresh_until_the_units_timeout(self):
        self.assertEqual(R.canary_gate(state(ticked=1500, done=False), NOW, "s3://x").status, R.PASS)
        self.assertEqual(R.canary_gate(state(ticked=R.TICK_TIMEOUT + 1, done=False), NOW, "s3://x").status, R.FAIL)


def cost_out(aws_per_job, bs_per_job, jobs=1000):
    tot = {"jobs": jobs, "list_priced_usd": aws_per_job * jobs, "list_per_job": aws_per_job, "blacksmith_usd": bs_per_job * jobs, "blacksmith_per_job": bs_per_job,
           "list_ratio": aws_per_job / bs_per_job, "ratio": aws_per_job / bs_per_job * 1.1}
    split = {"TOTAL": {"usd": {"idle": 1.0, "reserve_ebs": 2.0, "refill": 3.0, "cold_boot": 0.5, "busy": 3.5}}}
    return {"windows": {"7d": {"lo": "2026-11-26T23:45:00Z", "hi": "2026-11-29T04:00:00Z", "total": tot, "sets": {}}}, "split": {"window": split}, "notes": ["7d: asked from ..."]}


class CanaryState(unittest.TestCase):
    """read_canary_state reads the S3 copy as canaryd does (#123): --only-show-errors, S3's 404 is no state (canary not on the host), any other failure raises."""

    def run_with(self, code, err):
        import subprocess, types
        calls = []
        def fake(argv, **kw):
            calls.append(argv)
            return types.SimpleNamespace(returncode=code, stdout="", stderr=err)
        saved = subprocess.run
        subprocess.run = fake
        try:
            a = R.build_parser().parse_args(["--keys", "x", "--canary-state", R.CANARY_S3])
            return R.read_canary_state(a), calls
        finally:
            subprocess.run = saved

    def test_a_404_is_no_state_read_with_only_show_errors(self):
        (state, where), calls = self.run_with(1, f"download failed: {R.CANARY_S3} to - An error occurred (404) when calling the HeadObject operation: Not Found")
        self.assertIsNone(state)
        self.assertIn("does not exist", where)
        self.assertEqual(len(calls), 1)
        self.assertIn("--only-show-errors", calls[0])
        self.assertNotIn("--quiet", calls[0])
        self.assertIn("canary not on the host", R.canary_gate(state, NOW, where).note)

    def test_a_refusal_raises(self):
        with self.assertRaises(RuntimeError):
            self.run_with(1, "download failed: x An error occurred (AccessDenied) when calling the GetObject operation: Access Denied")
        with self.assertRaises(RuntimeError):
            self.run_with(1, "")


class Cost(unittest.TestCase):
    """The cost line is report-only: printed with its numbers, never a reason a key or the plane is NOT READY (andrew, Nov 29)."""

    def test_the_cost_line_is_reported_and_blocks_nothing(self):
        g = R.cost_gate(cost_out(0.1530, 0.0150))
        self.assertEqual((g.status, g.blocks), (INFO, False))
        self.assertIn("$0.1530/job vs Blacksmith $15.00 = $0.0150/job (10.20x)", g.value)
        self.assertTrue(any(d.startswith("TOTAL split last 24 h: idle $1.00 (10%), reserve EBS $2.00 (20%)") for d in g.detail), g.detail)
        self.assertFalse(hasattr(R, "BLACKSMITH_USD_PER_JOB"), "no cost bar: the $0.023 gate is gone")

    def test_no_job_served_is_reported_and_blocks_nothing(self):
        g = R.cost_gate({"windows": {}})
        self.assertEqual((g.status, g.blocks), (INFO, False))
        self.assertIn("not read", g.note)


class Failures(unittest.TestCase):
    """Reliability per key: the gate's failures row over the e2e rows' legs, held to e2e's run floor."""

    def run_(self, status, runs=12, key="mind-snapshot@50", note="Fisher's exact p 0.002"):
        return R.KeyRun(key, rows=[row(FAILURES_ROW, status, "4 of 12 (6 legs)", note)], S=legs("superci", runs, 50, 2, 1000), B=legs("blacksmith", runs, 50, 2, 5000))

    def setUp(self):
        self.assertTrue(hasattr(R, "failures_gate"), "ready.py judges each key's failure rate")

    def test_the_gates_row_decides_once_each_side_has_e2es_runs(self):
        self.assertEqual(R.failures_gate(self.run_(G.PASS)).status, R.PASS)
        g = R.failures_gate(self.run_(G.FAIL))
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("the gate FAILs it: Fisher's exact p 0.002", g.note)

    def test_under_e2es_run_floor_it_is_not_judged_whatever_the_row_says(self):
        g = R.failures_gate(self.run_(G.PASS, runs=G.MIN_SHARD_RUNS - 1))
        self.assertEqual(g.status, R.FAIL)
        self.assertIn(f"not judged: 9 superci and 9 Blacksmith runs, under {G.MIN_SHARD_RUNS} on a side", g.note)

    def test_no_row_or_no_run_is_not_read(self):
        self.assertIn("no `failures (superci)` row", R.failures_gate(R.KeyRun("a@50", rows=[row(G.E2E_ROW, G.PASS)])).note)
        self.assertEqual(R.failures_gate(R.KeyRun("a@50", error="the gate crashed")).note, "not read: the gate crashed")


class CappedRollback(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(R, "cap_gate"), "ready.py checks that the capped rollback is proven")

    def test_a_fresh_capped_dry_run_and_a_read_cap_check_pass(self):
        g = R.cap_gate(state(), NOW, "s3://x")
        self.assertEqual(g.status, R.PASS, g.note)
        self.assertIn("would roll back test-go", g.note)

    def test_a_real_capped_rollback_proves_it_without_a_dry_run(self):
        self.assertEqual(R.cap_gate(state(cap_proof=None, cap_rollback=True), NOW, "s3://x").status, R.PASS)

    def test_no_failed_or_stale_dry_run_fails(self):
        for s, why in ((state(cap_proof=None), "no capped dry run recorded"), (state(cap_proof="failed"), "the last capped dry run failed: exit 1"),
                       (state(proof_age=R.CAP_PROOF_FRESH + 60), "over 3 h")):
            g = R.cap_gate(s, NOW, "s3://x")
            self.assertEqual(g.status, R.FAIL, why)
            self.assertIn(why, g.note)

    def test_an_observe_that_cannot_read_the_listeners_state_fails_even_with_a_proof(self):
        for s, why in ((state(cap_check="error"), "could not read the listener's /state"), (state(cap_check=None), "no cap_check")):
            g = R.cap_gate(s, NOW, "s3://x")
            self.assertEqual(g.status, R.FAIL, why)
            self.assertIn(why, g.note)
        self.assertIn("canary not on the host", R.cap_gate(None, NOW, "s3://x does not exist").note)


class Identities(unittest.TestCase):
    """The gate holds each routed size to its routed keys' measured peak legs; the end-state target is a report (coordinator's ruling, Nov 29)."""

    def setUp(self):
        self.assertTrue(hasattr(R, "identity_gates"), "ready.py checks identity headroom against the routed peak")

    def gates(self, size, labeled, polled):
        return {g.gate: g for g in R.identity_gates(size, labeled, polled)}

    def test_the_floor_is_the_routed_keys_measured_peak_and_the_target_is_separate(self):
        self.assertEqual(R.ROUTED_PEAK_LEGS, {"4cpu": 419, "8cpu": 432})
        self.assertEqual(R.IDENTITY_TARGET, {"4cpu": 700, "8cpu": 500})

    def test_todays_hosts_pass(self):
        self.assertEqual([self.gates(s, n, n)["identities"].status for s, n in (("4cpu", 770), ("8cpu", 470))], [R.PASS, R.PASS], "4cpu 770 and 8cpu 470")

    def test_a_size_below_its_peak_blocks_naming_the_size_what_it_holds_and_needs(self):
        g = self.gates("8cpu", 400, 400)["identities"]
        self.assertEqual((g.status, g.blocks), (R.FAIL, True))
        self.assertIn("8cpu holds 400 identities labeled and polling, needs 432", g.note)
        self.assertEqual(self.gates("8cpu", 432, 432)["identities"].status, R.PASS, "at the peak passes")

    def test_the_target_is_reported_and_blocks_nothing(self):
        t = self.gates("8cpu", 470, 470)["identity target"]
        self.assertEqual((t.status, t.blocks), (R.INFO, False))
        self.assertIn("top up to 500", t.threshold)
        self.assertEqual(t.note, "30 short of the target")
        self.assertEqual(self.gates("4cpu", 770, 770)["identity target"].note, "at or over the target")
        ready, blocked, lines = R.verdict(["a@50"], {"a@50": ["8cpu"]}, R.identity_gates("8cpu", 470, 470))
        self.assertEqual(lines[-1], "READY", "470 of a 500 target, over the 432 peak: ready")

    def test_the_lower_of_labeled_and_polling_counts(self):
        g = self.gates("8cpu", 2000, 400)["identities"]
        self.assertEqual(g.status, R.FAIL)
        self.assertIn("400 labeled and polling", g.value)

    def test_no_datapoint_or_a_size_with_no_routed_peak_is_not_read(self):
        self.assertIn("not read: no IdentitiesPolling", self.gates("4cpu", 1500, None)["identities"].note)
        self.assertIn("no measured routed peak for 2cpu", self.gates("2cpu", 500, 500)["identities"].note)


class Verdict(unittest.TestCase):
    def gates(self, **fail):
        scopes = [("e2e median", "key a@50"), ("e2e tail", "key a@50"), ("e2e median", "key b"), ("e2e tail", "key b"), ("stalls", "region us-east-1"),
                  ("fallbacks", "size 4cpu"), ("queue p90", "size 4cpu"), ("reserve", "size 4cpu"), ("reserve", "size 8cpu"), ("quota", "region us-east-1"),
                  ("canary", "plane"), ("cost", "plane")]
        return [R.Gate(g, s, "v", "t", "n", R.FAIL if fail.get(f"{g}|{s}") else R.PASS, gating=s != "size 8cpu") for g, s in scopes]

    def test_every_gate_passing_is_ready(self):
        ready, blocked, lines = R.verdict(["a@50", "b"], {"a@50": ["4cpu"], "b": ["4cpu"]}, self.gates())
        self.assertTrue(ready)
        self.assertEqual(lines, ["key a@50: ready", "key b: ready", "READY"])

    def test_a_failing_gate_names_itself_and_blocks_only_the_keys_it_scopes(self):
        g = self.gates(**{"e2e tail|key a@50": True, "canary|plane": True})
        ready, blocked, lines = R.verdict(["a@50", "b"], {"a@50": ["4cpu"], "b": ["4cpu"]}, g)
        self.assertFalse(ready)
        self.assertEqual(lines[0], "key a@50: not ready (e2e tail key a@50, canary plane)")
        self.assertEqual(lines[1], "key b: not ready (canary plane)")
        self.assertEqual(lines[-1], "NOT READY (e2e tail key a@50; canary plane)")

    def test_a_size_no_key_ran_on_gates_nothing(self):
        g = [x if x.scope != "size 8cpu" else R.Gate("reserve", "size 8cpu", "-", "t", "n", R.FAIL, gating=False) for x in self.gates()]
        self.assertTrue(R.verdict(["a@50"], {"a@50": ["4cpu"]}, g)[0])
        self.assertTrue(any("size 8cpu" in line and "gates nothing" in line for line in R.render(g)))

    def test_a_failing_region_blocks_every_key(self):
        ready, blocked, lines = R.verdict(["a@50", "b"], {"a@50": ["4cpu"], "b": ["8cpu"]}, self.gates(**{"stalls|region us-east-1": True}))
        self.assertEqual(lines, ["key a@50: not ready (stalls region us-east-1)", "key b: not ready (stalls region us-east-1)", "NOT READY (stalls region us-east-1)"])

    def test_a_report_only_gate_never_holds_a_key_and_is_not_named(self):
        g = self.gates(**{"cost|plane": True}) + [R.Gate("reserve", "size 4cpu", "10", "t", "n", R.FAIL)]
        ready, blocked, lines = R.verdict(["a@50", "b"], {"a@50": ["4cpu"], "b": ["4cpu"]}, g)
        self.assertTrue(ready)
        self.assertEqual(lines, ["key a@50: ready", "key b: ready", "READY"])
        self.assertTrue(any(line.startswith("INFO  reserve") and "(report-only: FAIL)" in line for line in R.render(g)), R.render(g))

    def test_a_key_whose_sizes_are_unknown_is_blocked_by_every_failing_size(self):
        g = self.gates() + [R.Gate("fallbacks", "size 8cpu", "-", "t", "n", R.FAIL)]
        ready, blocked, lines = R.verdict(["a@50"], {"a@50": []}, g)
        self.assertFalse(ready)
        self.assertEqual(lines[0], "key a@50: not ready (fallbacks size 8cpu)")


class Main(unittest.TestCase):
    """main over stubbed reads: its lines, the final verdict and the exit code."""

    def readers(self, drawable=300, cost=(0.0150, 0.0150), canary=True, fallbacks=(1, 99), quota=4000.0, identities=(2000, 2000), canary_state=None):
        canary_state = canary_state or state()
        return {"fallbacks": lambda p, size, lo, hi: fallbacks, "drawable": lambda p, size, now: drawable, "handoffs": lambda p, size, lo, hi: {1: 10},
                "quota": lambda p, region: quota, "vcpu_peak": lambda p, region, lo, hi: 1000.0, "identities": lambda p, size, now: identities,
                "canary": lambda a: (canary_state if canary else None, "s3://x" if canary else "s3://x does not exist"), "timers": lambda on_host: None,
                "cost": lambda a: cost_out(*cost)}

    def key_run(self, key, window, a, outdir):
        S, B = legs("superci", 20, 50, 2.0, 1000, shards=10), legs("blacksmith", 20, 50, 2.0, 5000, shards=10)
        return R.KeyRun(key, rows=[row(G.E2E_ROW, G.PASS), row(G.E2E_TAIL_ROW, G.PASS), row(FAILURES_ROW, G.PASS)], S=S, B=B, jobs={}, out=os.path.join(outdir, "g.txt"))

    def stalls(self, a, plane, regions):
        return {r: ("PASS", 0.5, 1, 40, 2, 100, ["mind-snapshot"]) for r in regions}

    def run_main(self, key_run=None, stalls=None, **kw):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out):
            code = R.main(["--keys", "mind-snapshot@50", "--since", "2026-11-28T23:21:47Z", "--until", "2026-11-29T02:53:22Z", "--out", d, "--cache", d,
                           "--json", os.path.join(d, "r.json")], readers=self.readers(**kw), run_key_fn=key_run or self.key_run, stall_fn=stalls or self.stalls, now=NOW)
            import json
            js = json.load(open(os.path.join(d, "r.json")))
        return code, out.getvalue(), js

    def test_all_gates_passing_exit_0_and_say_ready(self):
        code, out, js = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], "READY")
        self.assertTrue(js["ready"])
        for gate in ("e2e median", "e2e tail", "failures", "stalls", "fallbacks", "queue p90", "identities", "quota", "canary", "capped rollback"):
            self.assertRegex(out, rf"(?m)^PASS\s+{gate}\s", gate)
        for gate in ("reserve", "cost"):
            self.assertRegex(out, rf"(?m)^INFO\s+{gate}\s", gate)

    def test_cost_far_over_blacksmith_is_still_ready_and_the_cost_line_is_kept(self):
        code, out, js = self.run_main(cost=(1.5000, 0.0150))
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], "READY")
        self.assertRegex(out, r"(?m)^INFO\s+cost\s+plane\s+.*\$1\.5000/job vs Blacksmith .*\(100\.00x\)")
        self.assertIn("$1.5000/job", js["cost"])
        self.assertTrue(js["ready"])

    def test_a_short_reserve_is_reported_and_ready(self):
        code, out, js = self.run_main(drawable=0)
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"(?m)^INFO\s+reserve\s+size 4cpu .*\(report-only: FAIL\)")

    def test_each_blocking_gate_alone_makes_it_not_ready(self):
        def key_run_with(rows):
            def run(key, window, a, outdir):
                r = self.key_run(key, window, a, outdir)
                r.rows = rows
                return r
            return run
        def stalls_failing(a, plane, regions):
            return {r: ("FAIL" if r == "us-east-1" else "PASS", 0.001, 6, 40, 0, 100, ["mind-snapshot"]) for r in regions}
        def queue_slow(key, window, a, outdir):
            r = self.key_run(key, window, a, outdir)
            r.S = legs("superci", 20, 50, 30.0, 1000, shards=10)
            return r
        e2e_ok = [row(G.E2E_ROW, G.PASS), row(G.E2E_TAIL_ROW, G.PASS)]
        cases = [
            ("a worse failure rate", dict(key_run=key_run_with(e2e_ok + [row(FAILURES_ROW, G.FAIL, note="Fisher's exact p 0.001")])), "failures key mind-snapshot@50"),
            ("e2e over its margin", dict(key_run=key_run_with([row(G.E2E_ROW, G.FAIL), row(G.E2E_TAIL_ROW, G.PASS), row(FAILURES_ROW, G.PASS)])), "e2e median key mind-snapshot@50"),
            ("stalls", dict(stalls=stalls_failing), "stalls region us-east-1"),
            ("fallbacks", dict(fallbacks=(30, 70)), "fallbacks size 4cpu"),
            ("queue p90", dict(key_run=queue_slow), "queue p90 size 4cpu"),
            ("the canary absent", dict(canary=False), "canary plane; capped rollback plane"),
            ("the capped rollback unproven", dict(canary_state=state(cap_proof=None)), "capped rollback plane"),
            ("quota short", dict(quota=500.0), "quota region us-east-1; quota region us-east-2"),
            ("identities short", dict(identities=(150, 150)), "identities size 4cpu"),
        ]
        for name, kw, named in cases:
            with self.subTest(name):
                code, out, js = self.run_main(**kw)
                self.assertEqual(code, 1, out[-600:])
                self.assertEqual(out.strip().splitlines()[-1], f"NOT READY ({named})")
                self.assertFalse(js["ready"])

    def test_e2e_failing_with_cost_far_over_stays_not_ready_on_e2e_alone(self):
        def failing(key, window, a, outdir):
            run = self.key_run(key, window, a, outdir)
            run.rows = [row(G.E2E_ROW, G.FAIL, note="slower on 4cpu"), row(G.E2E_TAIL_ROW, G.PASS), row(FAILURES_ROW, G.PASS)]
            return run
        code, out, js = self.run_main(key_run=failing, cost=(1.5000, 0.0150))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.strip().splitlines()[-1], "NOT READY (e2e median key mind-snapshot@50)")

    def test_a_reader_that_raises_is_a_failing_gate_not_a_crash(self):
        def boom(*a, **k):
            raise SystemExit("aws service-quotas get: AccessDenied")
        readers = self.readers()
        readers["quota"] = boom
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out):
            code = R.main(["--keys", "mind-snapshot@50", "--since", "2026-11-28T23:21:47Z", "--out", d, "--cache", d], readers=readers,
                          run_key_fn=self.key_run, stall_fn=self.stalls, now=NOW)
        self.assertEqual(code, 1)
        self.assertRegex(out.getvalue(), r"FAIL\s+quota\s+region us-east-1 .*not read: SystemExit: aws service-quotas get: AccessDenied")

    def test_a_key_with_no_window_fails_its_gates(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out):
            code = R.main(["--keys", "test-go", "--out", d, "--cache", d], readers=self.readers(), run_key_fn=self.key_run, stall_fn=self.stalls, now=NOW)
        self.assertEqual(code, 1)
        self.assertIn("no window", out.getvalue())


def keymap_file(d, keys):
    """A keys.json of {key: workflow}: each key's job and leg name are the key. A value that is a dict is the key's target as it is (keymap.py's `legs` among them)."""
    f = os.path.join(d, "keys.json")
    with open(f, "w") as fh:
        json.dump({"megpt": "test", "keys": {k: wf if isinstance(wf, dict) else {"workflow": wf, "job": k, "name": k, "sizes": [4]} for k, wf in keys.items()}}, fh)
    return f


class RunKey(unittest.TestCase):
    """run_key calls the gate in this process with the canary's arguments (the key's own workflow, job and legs from keymap.py, the run's shared listing,
    the canary's window) and keeps what evaluate_job saw."""

    def parsed(self, d):
        return R.build_parser().parse_args(["--keys", "x", "--cache", d, "--keymap", keymap_file(d, {"mind-snapshot": "lint-test-backend.yml", "test-go": "go.yml"})])

    def test_each_key_reads_its_own_workflow_and_a_running_window_shares_the_runs_listing(self):
        seen = []

        def fake_main(argv):
            seen.append(argv)
            S, B = [leg(1, 1, "superci", 50, 1)], [leg(2, 2, "blacksmith", 50, 1)]
            G.evaluate_job(S, B, 70.0, [])
            print("criteria")
            return 1
        saved = G.main, G.evaluate_job
        G.main, G.evaluate_job = fake_main, lambda S, B, c, u, *a, **k: [row(G.E2E_ROW, G.PASS)]
        try:
            with tempfile.TemporaryDirectory() as d:
                a = self.parsed(d)
                a.tick = int(NOW)
                run = R.run_key("mind-snapshot@50", (NOW - 3600, NOW - 60), a, d)
                plain = R.run_key("test-go", (NOW - 3600, None), a, d)
                at50 = R.run_key("test-go@50", (NOW - 3600, None), a, d)
                self.assertTrue(open(run.out).read().startswith("gate.py --profile ci-runners"))
        finally:
            G.main, G.evaluate_job = saved
        tail = lambda argv: argv[argv.index("job"):]
        self.assertEqual(tail(seen[0]), ["job", "mind-snapshot", "--workflow", "lint-test-backend.yml", "--job-name", "mind-snapshot", "--branch-glob", "*",
                                         "--since", T.iso(NOW - 3600), "--min-remaining", "1500", "--until", T.iso(NOW - 60), "--window-hours", "24", "--split", "50"])
        self.assertEqual(tail(seen[1]), ["job", "test-go", "--workflow", "go.yml", "--job-name", "test-go", "--branch-glob", "*", "--since", T.iso(NOW - 3600),
                                         "--min-remaining", "1500", "--share-tick", str(int(NOW)), "--window-hours", "24", "--baseline-until", T.iso(NOW - 3600)])
        self.assertEqual((run.error, run.code, [r.name for r in run.rows], run.ceiling), ("", 1, [G.E2E_ROW], 70.0))
        # the operator routes test-go as test-go@50 at the re-route: one window, its two halves, no 24 h baseline
        self.assertEqual(tail(seen[2])[-2:], ["--split", "50"])
        self.assertIn("--share-tick", seen[2])
        self.assertEqual((plain.error, at50.error), ("", ""))

    def test_a_key_whose_legs_are_in_several_workflows_names_each_to_the_gate(self):
        seen = []
        saved = G.main
        G.main = lambda argv: (seen.append(argv), 1)[1]
        target = {"workflow": "w0.yml", "job": "gate", "name": "gate", "sizes": [4], "bare": "gate", "legs": [{"workflow": "w0.yml", "name": "gate"},
                                                                                         {"workflow": "w1.yml", "name": "caller / gate"}, {"workflow": "w1.yml", "name": "other / gate"}]}
        try:
            with tempfile.TemporaryDirectory() as d:
                a = R.build_parser().parse_args(["--keys", "x", "--cache", d, "--keymap", keymap_file(d, {"multi": target})])
                R.run_key("multi@50", (NOW - 3600, NOW - 60), a, d)
        finally:
            G.main = saved
        got = seen[0][seen[0].index("job"):] if seen else []
        self.assertEqual(got[:9], ["job", "gate", "--workflow", "w0.yml", "--job-name", "gate", "--also-leg", "w1.yml=caller / gate", "--also-leg"], got)
        self.assertEqual(got[9:12], ["w1.yml=other / gate", "--bare-name", "gate"], got)

    def test_a_key_keymap_does_not_resolve_reads_nothing_and_says_why(self):
        saved = G.main
        G.main = lambda argv: self.fail("the gate ran for a key with no workflow")
        try:
            with tempfile.TemporaryDirectory() as d:
                run = R.run_key("no-gel-gate@50", (NOW - 3600, None), self.parsed(d), d)
        finally:
            G.main = saved
        self.assertIn("keymap.py does not resolve it", run.error)
        self.assertIn("no-gel-gate", run.error)
        self.assertEqual([g.status for g in R.e2e_gates(run)] + [R.failures_gate(run).status], [R.FAIL] * 3)

    def test_the_read_floor_and_a_refusal_are_the_runs_error(self):
        def floor(argv):
            raise SR.ReadFloor("1400 GitHub reads left")

        def refuse(argv):
            print("refusing: no GitHub App token (x)")
            raise SystemExit(2)
        saved = G.main
        try:
            with tempfile.TemporaryDirectory() as d:
                a = self.parsed(d)
                G.main = floor
                self.assertIn("read floor", R.run_key("test-go@50", (NOW - 60, None), a, d).error)
                G.main = refuse
                self.assertIn("refused or stopped (exit 2): refusing: no GitHub App token", R.run_key("test-go@50", (NOW - 60, None), a, d).error)
        finally:
            G.main = saved


class ReadCost(unittest.TestCase):
    """What one ready run reads from GitHub, counted at the gh call over a fake GitHub (no network): a listing of each workflow and one jobs read of each
    finished run, whatever the number of keys, as the canary's read model has it (readmodel.py). Nov 29, 11:34Z: two keys of lint-test-backend.yml over
    24 h spent 3,550 reads (3,021 runs' jobs listings, 3,414 pages, and the runs listings) and stopped at the floor before any key was judged."""

    RUNS, IN_FLIGHT = 120, 5  # each workflow's runs in the window (two listing pages of 100) and how many of them are still running

    def world(self, workflows, keys_per, t0):
        keys, runs, jobs, rid = {}, {}, {}, 10_000
        for w in range(workflows):
            wf = f"wf{w}.yml"
            names = [f"k{w}-{i}" for i in range(keys_per)]
            keys.update({n: wf for n in names})
            runs[wf] = []
            for r in range(self.RUNS):
                rid += 1
                created = t0 - 2 * 3600 + 50 * r
                done = r < self.RUNS - self.IN_FLIGHT
                runs[wf].append({"id": rid, "created_at": T.iso(created), "head_branch": "pr", "head_sha": f"s{rid}", "event": "pull_request", "status": "completed" if done else "in_progress",
                                 "conclusion": "success" if done else None, "run_attempt": 1, "path": f".github/workflows/{wf}"})
                superci = rid % 10 < 5  # @50: the last digit of the run id
                jobs[rid] = [{"id": rid * 100 + i, "run_id": rid, "run_attempt": 1, "name": n, "status": "completed" if done else "in_progress", "conclusion": "success" if done else None,
                              "head_sha": f"s{rid}", "head_branch": "pr", "created_at": T.iso(created), "started_at": T.iso(created + 4),
                              "completed_at": T.iso(created + 64 + (r * 7) % 5) if done else None,
                              **({"runner_group_name": "superci-pull", "runner_name": "superci-id-4cpu-1", "labels": ["superci-4cpu"]} if superci else
                                 {"runner_group_name": "Default", "runner_name": "blacksmith-4vcpu-ubuntu-2404-x", "labels": ["blacksmith-4vcpu-ubuntu-2404"]})}
                            for i, n in enumerate(names)]
        return keys, runs, jobs

    def fake_gh(self, runs, jobs, calls):
        import types, urllib.parse
        def answer(code, body):
            return types.SimpleNamespace(returncode=code, stdout=json.dumps(body) if code == 0 else "", stderr="" if code == 0 else "gh: Not Found (HTTP 404)")

        def gh(args, exception=None, scope="actions"):
            if args[:2] == ["api", "rate_limit"]:
                return types.SimpleNamespace(returncode=0, stdout="4900\n", stderr="")  # no budget counts this ask
            calls.append(args[1])
            path, _, query = args[1].partition("?")
            q = dict(urllib.parse.parse_qsl(query))
            parts = path.split("/")
            if "workflows" in parts:
                lo, hi = (T.ts(x) for x in q["created"].split(".."))
                got = [r for r in runs.get(parts[parts.index("workflows") + 1], []) if lo <= T.ts(r["created_at"]) <= hi]
                if q.get("per_page") == "1":
                    return answer(0, {"total_count": len(got), "workflow_runs": got[:1]})
                page = int(q.get("page", 1))
                return answer(0, {"total_count": len(got), "workflow_runs": got[100 * (page - 1):100 * page]})
            if parts[-1] == "jobs":
                js = jobs.get(int(parts[-2]), [])
                return answer(0, {"total_count": len(js), "jobs": js})
            if parts[-2] == "runs":
                return answer(0, next(r for rs in runs.values() for r in rs if r["id"] == int(parts[-1])))
            return answer(1, None)
        return gh

    @contextlib.contextmanager
    def faked(self, runs, jobs, left=4900):
        """GitHub as the fake (its calls in the yielded list, the rate limit at `left`), and the gate's AWS reads empty."""
        calls = []
        fake = self.fake_gh(runs, jobs, calls)

        def gh(args, exception=None, scope="actions"):
            if args[:2] == ["api", "rate_limit"]:
                import types
                return types.SimpleNamespace(returncode=0, stdout=f"{left}\n", stderr="")
            return fake(args, exception, scope)
        stubs = [(T.AUTH, "gh", gh), (T.AUTH, "require", lambda: None), (T, "require_ci_runners", lambda *a, **k: None), (G, "metric", lambda *a, **k: []),
                 (G.T, "insights", lambda *a, **k: []), (G.T, "gather", lambda *a, **k: {}), (G.T, "build", lambda j, ev: type("TL", (), {"wall": 1.0, "unexplained": 0.5})()),
                 (R, "READERS", Main("test_all_gates_passing_exit_0_and_say_ready").readers())]
        saved = [(o, n, o.__dict__.get(n), n in o.__dict__) for o, n, _ in stubs]
        for o, n, v in stubs:
            setattr(o, n, v)
        try:
            yield calls
        finally:
            for o, n, v, had in saved:
                if had:
                    setattr(o, n, v)
                else:
                    delattr(o, n)

    def args(self, d, keys, t0, extra=()):
        limits = os.path.join(d, "limits.tsv")
        with open(limits, "w") as fh:
            fh.writelines(f"{wf['workflow'] if isinstance(wf, dict) else wf}\t{k}\t600\tx\n" for k, wf in keys.items())
        argv = ["--keys", ",".join(f"{k}@50" for k in keys), "--cache", d, "--limits", limits, "--since", T.iso(t0 - 3 * 3600), "--sizes", "4cpu",
                "--stall-state", os.path.join(d, "stall"), "--out", d, *extra]
        a = R.build_parser().parse_args(argv)
        a.keymap, a.window_hours, a.tick = keymap_file(d, keys), 24, int(t0)
        return a, argv + ["--keymap", a.keymap, "--window-hours", "24"]

    def judged(self, d, keys, t0):
        a, _ = self.args(d, keys, t0)
        entries = [f"{k}@50" for k in keys]
        gh = SR.GitHub(d)
        gh.share_tick, gh.cache_dir = int(t0), d
        with contextlib.redirect_stdout(io.StringIO()):
            return R.judge(a, entries, {k: (t0 - 3 * 3600, None) for k in entries}, t0, R.READERS, None, None, d, gh)

    def reads(self, workflows, keys_per):
        t0 = time.time()
        keys, runs, jobs = self.world(workflows, keys_per, t0)
        with self.faked(runs, jobs) as calls, tempfile.TemporaryDirectory() as d:
            gates, key_runs, _ = self.judged(d, keys, t0)
        return len(calls), key_runs, list(calls)

    def test_the_plan_counts_finished_runs_not_yet_read_and_none_once_they_are(self):
        self.assertTrue(hasattr(R, "read_plan"), "ready.py works out its reads before it makes them")
        t0 = time.time()
        keys, runs, jobs = self.world(2, 2, t0)
        finished = self.RUNS - self.IN_FLIGHT
        with self.faked(runs, jobs), tempfile.TemporaryDirectory() as d:
            a, _ = self.args(d, keys, t0)
            entries = [f"{k}@50" for k in keys]
            windows = {k: (t0 - 3 * 3600, None) for k in entries}
            client = T.GitHub(SR.REPO, T.Cache(d))
            self.assertEqual(R.read_plan(a, entries, windows, client, t0), [("wf0.yml", finished, finished, finished), ("wf1.yml", finished, finished, finished)])
            self.judged(d, keys, t0)
            self.assertEqual(R.read_plan(a, entries, windows, client, t0), [("wf0.yml", finished, 0, 0), ("wf1.yml", finished, 0, 0)], "the cache holds every run read")

    def test_a_key_whose_legs_are_in_two_workflows_is_judged_on_both_and_each_is_listed_once(self):
        t0 = time.time()
        keys, runs, jobs = self.world(2, 1, t0)  # wf0.yml's runs hold jobs named k0-0, wf1.yml's k1-0
        target = {"workflow": "wf0.yml", "job": "gate", "name": "k0-0", "sizes": [4], "legs": [{"workflow": "wf0.yml", "name": "k0-0"}, {"workflow": "wf1.yml", "name": "k1-0"}]}
        finished = self.RUNS - self.IN_FLIGHT
        with self.faked(runs, jobs) as calls, tempfile.TemporaryDirectory() as d:
            a, _ = self.args(d, {"multi": target}, t0)
            entries = ["multi@50"]
            windows = {"multi@50": (t0 - 3 * 3600, None)}
            plan = R.read_plan(a, entries, windows, T.GitHub(SR.REPO, T.Cache(d)), t0)
            _, key_runs, _ = self.judged(d, {"multi": target}, t0)
        self.assertEqual(plan, [("wf0.yml", finished, finished, finished), ("wf1.yml", finished, finished, finished)], "both workflows' runs are read for the key")
        (run,) = key_runs
        self.assertEqual(run.error, "")
        self.assertEqual({o.name for o in run.S + run.B}, {"k0-0", "k1-0"}, "legs of both workflows are judged")
        self.assertEqual(sorted({c.split("/workflows/")[1].split("/")[0] for c in calls if "/workflows/" in c}), ["wf0.yml", "wf1.yml"], "the runs of each workflow listed")

    def test_a_run_that_would_cross_the_floor_refuses_before_reading_any_jobs(self):
        t0 = time.time()
        keys, runs, jobs = self.world(2, 2, t0)
        for left, code in ((SR.MIN_REMAINING + 100, 2), (4900, 0)):
            with self.faked(runs, jobs, left=left) as calls, tempfile.TemporaryDirectory() as d:
                _, argv = self.args(d, keys, t0)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        got = R.main(argv, now=t0)
                    except SystemExit as e:  # a ready.py that does not know an option: a failed assertion below, not an error
                        got = f"exit {e.code}"
                jobs_read = [c for c in calls if c.split("?")[0].endswith("/jobs")]
            if code == 2:
                self.assertEqual(got, 2, out.getvalue()[-500:])
                self.assertIn(f"refusing: judging these keys would read about {2 * (self.RUNS - self.IN_FLIGHT)} more from GitHub and 100 are left above the floor", err.getvalue())
                self.assertEqual(jobs_read, [], "no jobs read")
            else:
                self.assertIn(got, (0, 1), err.getvalue()[-500:])
                self.assertIn(f"reads planned: about {2 * (self.RUNS - self.IN_FLIGHT)} of the {4900 - SR.MIN_REMAINING} above the floor", out.getvalue())
                self.assertEqual(len(jobs_read), 2 * (self.RUNS - self.IN_FLIGHT), "each finished run's jobs read once")

    def test_every_key_is_judged_on_its_own_workflow(self):
        n, key_runs, _ = self.reads(2, 3)
        self.assertEqual([(r.key, r.error) for r in key_runs if r.error], [], "every key's gate ran")
        for r in key_runs:
            self.assertTrue(r.S and r.B and all(o.name == r.key.split("@")[0] for o in r.S + r.B), f"{r.key} judged on its own legs")

    def test_reads_grow_with_workflows_and_runs_not_with_keys(self):
        few, _, _ = self.reads(2, 2)
        many, _, calls = self.reads(2, 6)
        self.assertEqual(many, few, "three times the keys of each workflow read nothing more")
        listing = 1 + -(-self.RUNS // 100)  # the count, then pages of 100
        finished = 2 * (self.RUNS - self.IN_FLIGHT)
        self.assertLessEqual(many, 2 * listing + finished, f"a listing of each workflow and one jobs read of each finished run: {collections.Counter(c.split('?')[0].rsplit('/', 1)[-1] for c in calls)}")


if __name__ == "__main__":
    unittest.main()
