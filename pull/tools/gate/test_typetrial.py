"""Pure parts of typetrial.py, on a window written by hand: python3 -I test_typetrial.py (no AWS, no GitHub, but pull/tools must be findable: SUPERCI_TOOLS)."""
import contextlib
import io
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import typetrial as TT  # noqa: E402

G, T = TT.load_gate(TT.tools_dir(None))


def ev(name, inst, t, **kw):
    return {"ev": name, "inst": inst, "t": t, **kw}


def obs(fleet, name, queue, wall, run):
    return G.Obs(1, run, "", "", fleet, True, queue, wall, False, 1, False, name)


def window(runs, s_queue, s_wall, b_queue, b_wall):
    """`runs` runs each of the 8 vCPU shards 1..10 on both halves: superci's (queue, wall) against Blacksmith's, each leg a little off its half's figure (+-3%, by
    run and shard, as legs are) so a permutation test has something to permute."""
    jit = lambda r, k, salt: 1 + 0.03 * (((r * 7 + k * 3 + salt) % 5) - 2) / 2
    S = [obs("superci", f"unit-tests ({k}, superci-8cpu, 8)", s_queue, s_wall * jit(r, k, 0), r) for r in range(runs) for k in range(1, 11)]
    B = [obs("blacksmith", f"unit-tests ({k}, blacksmith-8vcpu-ubuntu-2404, 8)", b_queue, b_wall * jit(r, k, 1), r) for r in range(runs) for k in range(1, 11)]
    return S, B


class Pure(unittest.TestCase):
    def test_boot_is_launch_request_to_first_warm_ready_and_pool_launches_are_apart(self):
        events = [ev("machine.launched", "i-a", 1000.0, type="m8a.2xlarge", step="fast-on-demand", requested="2026-11-28T19:00:00Z"),
                  ev("machine.launched", "i-b", 2000.0, type="m8a.2xlarge", step="hib-m8a.2xlarge"),
                  ev("machine.launched", "i-c", 3000.0, type="m8a.2xlarge", step="x"),
                  ev("warm.ready", "i-a", T.ts("2026-11-28T19:00:48Z") + 0.5, offset_ms=-500),
                  ev("warm.ready", "i-a", T.ts("2026-11-28T19:30:00Z"), offset_ms=0),  # a later one (a resume) never replaces the first
                  ev("warm.ready", "i-b", 2043.0, offset_ms=0),
                  ev("warm.ready", "i-c", 3000.0 + TT.BOOT_MAX_S + 1, offset_ms=0)]  # too long: not a boot
        b = TT.boots_of(events, T.ts, T.on_listener_clock)
        self.assertAlmostEqual(b["i-a"][2], 48.0, places=3)
        self.assertEqual((b["i-a"][0], b["i-a"][1]), ("m8a.2xlarge", "live"))
        self.assertEqual(b["i-b"][1:], ("pool", 43.0))
        self.assertNotIn("i-c", b)

    def test_cost_prices_boot_plus_wall_at_the_types_hourly_price_not_the_records(self):
        boots = {"i-a": ("m8a.2xlarge", "live", 48.0), "i-b": ("m8a.2xlarge", "live", 50.0)}
        recs = [{"type": "m8a.2xlarge", "inst": "i-a", "wall_ms": 52000, "usd": 99.0},
                {"type": "m8a.2xlarge", "inst": "i-zz", "wall_ms": 60000},  # no warm.ready: the median boot, and said
                {"type": "m8azn.3xlarge", "inst": "i-a", "wall_ms": 52000},
                {"type": "m8a.2xlarge", "inst": "i-b", "wall_ms": 0}]      # no wall: no job
        rows = TT.job_costs(recs, boots, "m8a.2xlarge")
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(rows[0][0], (0.48688 + TT.EXTRA_USD_H) * 100 / 3600, places=6)
        self.assertEqual([r[3] for r in rows], [True, False])
        self.assertEqual(rows[1][2], 50.0)

    def test_the_two_trial_types_against_m8azn_land_where_the_order_said(self):
        # m8azn.3xlarge: 48 s boot + 48 s job; m8a.2xlarge: same boot, job 10% longer. Blacksmith: a 58 s job bills one minute, $0.016.
        m8azn = TT.price_h("m8azn.3xlarge") * (48 + 48) / 3600
        m8a = TT.price_h("m8a.2xlarge") * (48 + 53) / 3600
        bs = TT.blacksmith_usd(58, G.BLACKSMITH_USD_PER_VCPU_MIN)
        self.assertAlmostEqual(bs, 0.016)
        self.assertGreater(m8azn / bs, 2.0)  # a job that bills one minute: 2.1x; with some jobs billed two, the day's mean is about 1.7x
        self.assertLess(m8a / bs, 1.0)
        self.assertEqual(TT.blacksmith_usd(61, G.BLACKSMITH_USD_PER_VCPU_MIN), 0.032)

    def test_shard_table_pairs_the_8cpu_legs_and_takes_the_geometric_mean(self):
        mk = lambda fleet, name, wall, run: G.Obs(1, run, "", "", fleet, True, 1.0, wall, False, 1, False, name)
        S = [mk("superci", "unit-tests (1, superci-8cpu, 8)", w, r) for r, w in enumerate([45.0] * 10)] + [mk("superci", "unit-tests (2, superci-4cpu, 4)", 90.0, 1)]
        B = [mk("blacksmith", "unit-tests (1, blacksmith-8vcpu-ubuntu-2404, 8)", w, r) for r, w in enumerate([50.0] * 10)]
        rows, gm, n, gt, nt = TT.shard_table(S, B, None, G, T)
        self.assertEqual(len(rows), 1)  # the 4cpu leg is another size
        self.assertAlmostEqual(gm, 0.9)
        self.assertEqual((n, nt), (1, 1))
        self.assertEqual(TT.half_runs(S, G), 10)

    def test_the_shard_table_reads_queue_plus_wall_when_asked_which_is_what_a_split_is_judged_on(self):
        S, B = window(10, 6.0, 45.0, 1.0, 50.0)
        _, wall_gm, n, _, _ = TT.shard_table(S, B, None, G, T)
        _, e2e_gm, n2, tail_gm, nt = TT.shard_table(S, B, None, G, T, sample=G.e2e_sample)
        self.assertAlmostEqual(wall_gm, 0.9, places=1)
        self.assertAlmostEqual(e2e_gm, 1.0, places=1)  # 6 + 45 against 1 + 50
        self.assertAlmostEqual(tail_gm, 1.0, places=1)
        self.assertEqual((n, n2, nt), (10, 10, 10))
        self.assertEqual(TT.half_runs(S, G, sample=G.e2e_sample), 10)
        self.assertEqual(TT.half_runs([obs("superci", "unit-tests (1, superci-8cpu, 8)", None, 45.0, 1)], G, sample=G.e2e_sample), 0)  # a rerun has no queue wait: no sample
        self.assertEqual(TT.half_runs([obs("superci", "unit-tests (1, superci-8cpu, 8)", None, 45.0, 1)], G), 1)

    def test_a_split_rolls_back_on_queue_plus_wall_and_wall_is_report_only_in_the_gate_we_read(self):
        self.assertIn(G.E2E_ROW, G.ROLLBACK_ROWS)
        self.assertIn(G.E2E_TAIL_ROW, G.ROLLBACK_ROWS)
        self.assertNotIn(G.SHARD_ROW, G.ROLLBACK_ROWS)
        self.assertEqual((G.E2E_ROW, G.E2E_TAIL_ROW), ("queue + wall (per shard)", "queue + wall tail (per shard)"))
        # 55 s of wall and a 1 s queue against Blacksmith's 50 s and 1 s: 56 / 51 is 1.098x end to end, inside the 10% margin, though the wall alone is 1.10x
        S, B = window(12, 1.0, 55.0, 1.0, 50.0)
        row, tail = G.e2e_row(S, B, None), G.e2e_tail_row(S, B, None)
        self.assertEqual((row.name, tail.name), (G.E2E_ROW, G.E2E_TAIL_ROW))
        self.assertEqual((row.status, tail.status), ("PASS", "PASS"))
        S, B = window(12, 1.0, 60.0, 1.0, 50.0)  # 61 / 51 is 1.196x
        self.assertEqual((G.e2e_row(S, B, None).status, G.e2e_tail_row(S, B, None).status), ("FAIL", "FAIL"))
        S, B = window(12, 1.0, 45.0, 1.0, 50.0)
        self.assertEqual((G.e2e_row(S, B, None).status, G.e2e_tail_row(S, B, None).status), ("PASS", "PASS"))

    def test_the_price_table_is_the_listeners(self):
        prices = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "prices.go")
        if not os.path.exists(prices):
            self.skipTest("pull/prices.go is not beside the tools")
        with open(prices) as fh:
            src = fh.read()
        for typ, usd in TT.LIST_USD_H.items():
            m = re.search(r'"%s":\s*([0-9.]+)' % re.escape(typ), src)
            self.assertIsNotNone(m, typ)
            self.assertAlmostEqual(float(m.group(1)), usd, places=5, msg=typ)

    def test_a_pool_machine_has_a_larger_root_and_costs_more_an_hour(self):
        self.assertAlmostEqual(TT.price_h("m8a.2xlarge"), 0.48688 + 80 * 0.08 / 730 + 125 * 0.04 / 730 + 0.005, places=6)
        want = 0.48688 + 112 * 0.08 / 730 + 875 * 0.04 / 730 + 1000 * 0.005 / 730 + 0.005  # 32 GiB + 80 GB at 1,000 MiB/s, 4,000 IOPS
        self.assertAlmostEqual(TT.pool_price_h("m8a.2xlarge"), want, places=6)
        self.assertGreater(TT.pool_price_h("m8a.2xlarge"), TT.price_h("m8a.2xlarge") * 1.05)

    def test_the_listeners_busy_usd_is_cross_checked_against_the_list_price(self):
        plain, pool = TT.price_h("m8a.2xlarge"), TT.pool_price_h("m8a.2xlarge")
        flat = 8 * 0.155 + 0.0206  # the rate every on-demand machine was priced at before #101: m8azn.3xlarge's price over 8 vCPUs
        rec = lambda rate, **kw: {"type": "m8a.2xlarge", "wall_ms": 50000, "busy_usd": rate * 50 / 3600, **kw}
        recs = [rec(plain), rec(plain * 1.01), rec(pool), rec(flat), {"type": "m8a.2xlarge", "wall_ms": 50000}, {"type": "m8azn.3xlarge", "wall_ms": 50000, "busy_usd": 1.0}]
        xc = TT.cross_check(recs, "m8a.2xlarge")
        self.assertEqual((xc["n"], xc["plain"], xc["pool"], xc["off"]), (4, 2, 1, 1))
        self.assertEqual(TT.rate_class({"wall_ms": 1000}, "m8a.2xlarge"), None)
        # a job the listener charged at a pool machine's root is priced at it here too
        boots = {"i-a": ("m8a.2xlarge", "live", 48.0)}
        rows = TT.job_costs([dict(rec(pool), inst="i-a"), dict(rec(plain), inst="i-a")], boots, "m8a.2xlarge")
        self.assertAlmostEqual(rows[0][0], pool * 98 / 3600, places=6)
        self.assertAlmostEqual(rows[1][0], plain * 98 / 3600, places=6)

    def test_a_listener_that_prices_at_neither_rate_holds_the_cost_row_back(self):
        # the whole of run(), on a window of its own: the listener's records, boot events and no GitHub read (--skip-gate)
        flat = 8 * 0.155 + 0.0206
        recs = [{"type": "m8a.2xlarge", "inst": f"i-{i}", "wall_ms": 50000, "busy_usd": flat * 50 / 3600, "conclusion": "success", "queue_time": "2999-01-01T00:00:00Z"} for i in range(30)]
        events = [e for i in range(30) for e in (ev("machine.launched", f"i-{i}", 1000.0 + i, type="m8a.2xlarge", step="x"), ev("warm.ready", f"i-{i}", 1048.0 + i))]
        saved = (TT.read_records, TT.read_events)
        TT.read_records, TT.read_events = (lambda *a, **k: recs), (lambda *a, **k: events)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = TT.main(["--switch", "2026-11-28T19:00:00Z", "--type", "m8a.2xlarge", "--skip-gate", "--baseline-hours", "0", "--min-legs", "10", "--min-boots", "10"])
        finally:
            TT.read_records, TT.read_events = saved
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("cross-check with the listener's own prices", text)
        self.assertIn("30 m8a.2xlarge records", text)
        self.assertRegex(text, r"verdict for m8a.2xlarge since .*: INCONCLUSIVE")

    def test_verdict_fails_on_any_fail_and_waits_on_a_section_not_judged(self):
        ok = (TT.PASS, "x")
        self.assertEqual(TT.verdict(ok, ok, ok, ok)[0], TT.PASS)
        self.assertEqual(TT.verdict(ok, (TT.NOISE, "n"), ok, ok)[0], TT.NOISE)
        self.assertEqual(TT.verdict((TT.NOISE, "n"), ok, (TT.FAIL, "f"), ok)[0], TT.FAIL)

    def test_the_oom_marks_are_exits_and_signals_not_test_names(self):
        quiet = "(pass) a killed run is retried [3ms]\nProcess completed with exit code 1.\n"
        self.assertIsNone(TT.OOM_PAT.search(quiet))
        loud = "Process completed with exit code 137.\n"
        self.assertTrue(TT.OOM_PAT.search(loud) and TT.OOM_137.search(loud))
        self.assertTrue(TT.OOM_PAT.search("test-files: a.test.ts terminated by SIGKILL; stopping\n"))


if __name__ == "__main__":
    unittest.main()
