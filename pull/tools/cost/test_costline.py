#!/usr/bin/env python3
"""Tests of costline's split of the spend on a small synthetic timeline. No AWS: python3 -I test_costline.py (from any directory)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import costline as C  # noqa: E402

T0 = 1_000_000.0  # an arbitrary epoch second; every time below is T0 + seconds


def row(ev, inst, t, **kw):
    r = {"ev": ev, "inst": inst, "t_ms": str((T0 + t) * 1000), "eid": f"{ev}-{inst}-{t}"}
    r.update({k: str(v) for k, v in kw.items()})
    return r


def iso_(t):
    return C.iso(T0 + t)


def machine(**kw):
    m = {"inst": "i-x", "set": "superci-4cpu", "type": "m8azn.xlarge", "lifecycle": "on-demand", "hib": False, "L": T0}
    m.update(kw)
    return m


def rec(start, finish, queued=None, warm=True):
    return {"start": T0 + start, "finish": T0 + finish, "queued": T0 + queued if queued is not None else None, "warm": warm, "launched": None,
            "set": "superci-4cpu", "type": "m8azn.xlarge", "lifecycle": "on-demand"}


def secs(segs):
    out = {}
    for part, a, b in segs:
        out[part] = out.get(part, 0.0) + (b - a)
    return out


class Segments(unittest.TestCase):
    def test_reserve_machine_that_slept_then_idled_then_took_a_job(self):
        # launched 0, warm.ready 40, asleep until EC2 reports it running at 640, the job is queued at 700, got at 702, starts 703, finishes 763, ended 768
        m = machine(hib=True, W=T0 + 40, R2=T0 + 640, JG=T0 + 702, ended=T0 + 768, rec=rec(703, 763, queued=700))
        got = C.split_segments(m)
        self.assertEqual(got, [("refill", T0, T0 + 40), ("idle", T0 + 640, T0 + 700), ("cold_boot", T0 + 700, T0 + 703), ("busy", T0 + 703, T0 + 763), ("refill", T0 + 763, T0 + 768)])
        # the 600 s asleep are in no part: 768 s alive, 168 billed
        self.assertAlmostEqual(sum(secs(got).values()), 40 + 60 + 3 + 60 + 5)

    def test_resume_for_a_waiting_job_is_cold_boot_from_the_resume(self):
        # the job was queued at 630, before the machine's R2 at 640: everything from R2 to the job's start is a resume for a waiting job
        m = machine(hib=True, W=T0 + 40, R2=T0 + 640, JG=T0 + 650, ended=T0 + 700, rec=rec(652, 692, queued=630))
        s = secs(C.split_segments(m))
        self.assertEqual(s["cold_boot"], 12)
        self.assertNotIn("idle", s)
        self.assertEqual(s["busy"], 40)

    def test_running_pool_machine(self):
        m = machine(W=T0 + 37, JG=T0 + 100, ended=T0 + 135, rec=rec(101, 131, queued=99))
        s = secs(C.split_segments(m))
        self.assertEqual(s, {"idle": 100, "refill": 1 + 4, "busy": 30})  # boot 37 and wait 63 are the pool's; job.got to start and finish to end are turnover

    def test_cold_machine_launched_for_a_waiting_job(self):
        m = machine(rec=rec(20, 50, queued=-1, warm=False), ended=T0 + 55, lifecycle="spot", set="superci-2cpu")
        self.assertEqual(secs(C.split_segments(m)), {"cold_boot": 20, "busy": 30, "refill": 5})

    def test_machine_with_no_job(self):
        pool = machine(W=T0 + 37, ended=T0 + 200)
        self.assertEqual(secs(C.split_segments(pool)), {"idle": 200})
        reserve_asleep = machine(hib=True, W=T0 + 40, ended=T0 + 5000)  # parked, never resumed: only its refill is billed awake in the marks
        self.assertEqual(secs(C.split_segments(reserve_asleep)), {"refill": 40})
        reserve_woken = machine(hib=True, W=T0 + 40, R2=T0 + 900, ended=T0 + 1000)  # resumed and then ended without a job
        self.assertEqual(secs(C.split_segments(reserve_woken)), {"refill": 40, "idle": 100})

    def test_reserve_machine_taken_before_it_slept_is_idle_after_boot(self):
        m = machine(hib=True, W=T0 + 40, JG=T0 + 60, ended=T0 + 100, rec=rec(61, 91, queued=59))
        self.assertEqual(secs(C.split_segments(m)), {"refill": 40 + 1 + 9, "idle": 20, "busy": 30})

    def test_cap_and_overlap(self):
        m = machine(W=T0 + 37, JG=T0 + 100, ended=T0 + 135, rec=rec(101, 131))
        capped = C.split_segments(m, cap=T0 + 110)
        self.assertEqual(secs(capped), {"idle": 100, "refill": 1, "busy": 9})
        segs = C.split_segments(m)
        for (_, _, b1), (_, a2, _) in zip(segs, segs[1:]):
            self.assertLessEqual(b1, a2)  # parts never overlap

    def test_marks_out_of_order_never_make_negative_seconds(self):
        m = machine(W=T0 + 50, JG=T0 + 40, ended=T0 + 60, rec=rec(45, 55))
        for _, a, b in C.split_segments(m):
            self.assertLess(a, b)


class Build(unittest.TestCase):
    def test_machines_from_rows_and_states(self):
        rows = [
            row("machine.launched", "i-a", 0, set="superci-4cpu", type="m8azn.xlarge", lifecycle="on-demand", step="hib-spread"),
            row("warm.ready", "i-a", 40, offset_ms=500),
            row("job.got", "i-a", 702, offset_ms=500, dur_ms=61000),
            row("machine.ended", "i-a", 768),
            row("poweroff", "i-a", 764, offset_ms=500),
            row("job.record", "i-a", 763, wall_ms=60000, set="superci-4cpu", type="m8azn.xlarge", lifecycle="on-demand", warm=1, queue_time=iso_(700),
                start_time=iso_(703), finish_time=iso_(763), launched=iso_(0)),
            row("machine.launched", "i-b", 5, set="superci-4cpu", type="m8azn.xlarge", lifecycle="on-demand", step="fast-m8azn.xlarge-on-demand"),
        ]
        states = [("i-a", "pending", T0 + 1), ("i-a", "running", T0 + 4), ("i-a", "pending", T0 + 637), ("i-a", "running", T0 + 640), ("i-a", "shutting-down", T0 + 768)]
        ms = C.build_machines(rows, states)
        a = ms["i-a"]
        self.assertTrue(a["hib"])
        self.assertAlmostEqual(a["W"], T0 + 40.5)  # a machine mark is moved onto the listener's clock by its offset_ms
        self.assertAlmostEqual(a["R2"], T0 + 640)
        self.assertAlmostEqual(a["A"], 61.0)
        self.assertAlmostEqual(a["rec"]["start"] - a["rec"]["queued"], 3.0)
        self.assertFalse(ms["i-b"]["hib"])
        self.assertNotIn("R2", ms["i-b"])

    def test_launch_older_than_the_lookback_comes_from_the_job_record(self):
        rows = [row("job.record", "i-c", 100, wall_ms=30000, set="superci-4cpu", type="m8a.xlarge", lifecycle="on-demand", warm=1, queue_time=iso_(70),
                    start_time=iso_(71), finish_time=iso_(101), launched=iso_(-20000))]
        m = C.build_machines(rows, [("i-c", "running", T0 - 19990), ("i-c", "running", T0 + 60)])["i-c"]
        self.assertAlmostEqual(m["L"], T0 - 20000)
        self.assertTrue(m["hib"])  # two `running`: it slept
        self.assertEqual(m["type"], "m8a.xlarge")

    def test_duplicate_job_record_counts_once(self):
        r = row("job.record", "i-d", 100, wall_ms=30000, set="superci-4cpu", type="m8a.xlarge", lifecycle="on-demand", warm=1, start_time=iso_(71), finish_time=iso_(101), launched=iso_(0))
        r2 = dict(r, eid="again", start_time=iso_(500), finish_time=iso_(530))
        m = C.build_machines([row("machine.launched", "i-d", 0, set="superci-4cpu", type="m8a.xlarge", lifecycle="on-demand", step="fast-x"), r, r2])["i-d"]
        self.assertAlmostEqual(m["rec"]["start"], T0 + 71)


class Window(unittest.TestCase):
    def rep(self, total, ebs, awake_h, busy=0.0, set_name="superci-4cpu"):
        return {"sets": {set_name: {"list_priced_usd": total, "hibernated_usd": ebs, "awake_machine_h": awake_h, "busy_usd": busy}}}

    def fleet(self):
        a = machine(inst="i-a", hib=True, W=T0 + 40, R2=T0 + 640, JG=T0 + 702, ended=T0 + 768, rec=rec(703, 763, queued=700))
        b = machine(inst="i-b", W=T0 + 37, JG=T0 + 100, ended=T0 + 135, rec=rec(101, 131, queued=99))
        return {"i-a": a, "i-b": b}

    def test_five_parts_sum_to_the_set_total(self):
        rate = C.LIST_OD["m8azn.xlarge"] + C.volume_extras("superci-4cpu")
        marked_h = (168 + 135) / 3600  # the two machines' billed seconds
        total, ebs = 1.0, 0.25
        awake_h = marked_h + 100 / 3600  # the gauge holds 100 s the marks do not: a reserve machine's hibernation
        awake_usd = total - ebs
        out = C.split_window(self.rep(total, ebs, awake_h), self.fleet(), {}, T0 - 10, T0 + 1000)["superci-4cpu"]
        self.assertAlmostEqual(sum(out["usd"].values()), total)
        self.assertAlmostEqual(out["usd"]["reserve_ebs"], ebs)
        self.assertAlmostEqual(out["usd"]["busy"], (60 + 30) / 3600 * rate)
        self.assertAlmostEqual(out["usd"]["cold_boot"], 3 / 3600 * rate)
        self.assertAlmostEqual(out["usd"]["idle"], (60 + 100) / 3600 * rate)
        measured = (303 - 90 - 3 - 160) / 3600 * rate  # what is left: refill, boot 40 and 5 of teardown for a, 1 and 4 for b
        self.assertAlmostEqual(out["usd"]["refill"], awake_usd - out["usd"]["busy"] - out["usd"]["cold_boot"] - out["usd"]["idle"])
        self.assertGreater(out["unmarked_usd"], 0)
        self.assertEqual(out["unmarked_to"], "refill")
        self.assertAlmostEqual(out["usd"]["refill"] - out["unmarked_usd"], measured)

    def test_marks_beyond_the_gauge_scale_down_but_still_sum(self):
        out = C.split_window(self.rep(0.04, 0.01, 0.05), self.fleet(), {}, T0 - 10, T0 + 1000)["superci-4cpu"]
        self.assertLess(out["unmarked_usd"], 0)
        self.assertAlmostEqual(sum(out["usd"].values()), 0.04)
        self.assertAlmostEqual(out["usd"]["reserve_ebs"], 0.01)
        self.assertLess(out["scale"], 1.0)

    def test_window_clips_a_machine_at_its_edges(self):
        # only the busy minute of machine a: window 703 to 763
        out = C.split_seconds(self.fleet(), T0 + 703, T0 + 763)
        by_part = {}
        for (s, part, tag, ty, lc, h), x in out.items():
            by_part[part] = by_part.get(part, 0) + x
        self.assertEqual(by_part["busy"], 60 + 0)  # machine b is done by 135
        self.assertNotIn("idle", by_part)

    def test_detail_names_each_measured_second_and_sums_to_the_parts(self):
        out = C.split_window(self.rep(1.0, 0.25, (168 + 135 + 100) / 3600), self.fleet(), {}, T0 - 10, T0 + 1000)["superci-4cpu"]
        self.assertAlmostEqual(sum(out["detail_usd"].values()), 1.0)
        self.assertAlmostEqual(out["detail_usd"]["reserve_ebs: asleep volumes (gauge)"], 0.25)
        self.assertAlmostEqual(out["detail_usd"]["refill: hibernating until the gauge lists it asleep (unmarked, estimated)"], out["unmarked_usd"])
        rate = C.LIST_OD["m8azn.xlarge"] + C.volume_extras("superci-4cpu")
        self.assertAlmostEqual(out["detail_usd"]["idle: resumed, awake before a job was queued"], 60 / 3600 * rate)
        self.assertAlmostEqual(out["detail_usd"]["idle: pool boot and hydrate, launch to warm.ready"], 37 / 3600 * rate)
        self.assertAlmostEqual(out["detail_usd"]["refill: reserve boot and hydrate, launch to warm.ready"], 40 / 3600 * rate)

    def test_tags_say_why_a_second_is_in_its_part(self):
        m = machine(hib=True, W=T0 + 40, R2=T0 + 640, JG=T0 + 702, ended=T0 + 768, rec=rec(703, 763, queued=700))
        self.assertEqual([(p, g) for p, a, b, g in C.split_segments(m, tags=True)],
                         [("refill", "reserve boot and hydrate, launch to warm.ready"), ("idle", "resumed, awake before a job was queued"), ("cold_boot", "resume for a waiting job, queued to start"),
                          ("busy", "job wall"), ("refill", "turnover: finish to end")])

    def test_line_names_the_five_parts(self):
        total = {"usd": {"idle": 10.0, "reserve_ebs": 5.0, "refill": 20.0, "cold_boot": 1.0, "busy": 14.0}}
        line = C.split_line("today", "superci-4cpu", total)
        self.assertEqual(line, "superci-4cpu split today: idle $10.00 (20%), reserve EBS $5.00 (10%), refill $20.00 (40%), cold boot $1.00 (2%), busy $14.00 (28%)")
        self.assertIsNone(C.split_line("today", "superci-16cpu", {"usd": dict.fromkeys(C.PARTS, 0.0)}))


if __name__ == "__main__":
    unittest.main()
