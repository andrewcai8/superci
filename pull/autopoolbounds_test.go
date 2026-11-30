package main

import (
	"context"
	"fmt"
	"testing"
	"time"
)

// Each size follows its own tuning over the rule, in both shipped overrides (the one that deploys and the routed one that
// routing runs): superci-4cpu quantile 0.90 over 30 minutes, superci-8cpu quantile 0.95 over 30 minutes, and both step down
// after 300 s (v4/idlecost/REPORT.md, step 1).
func TestAutopoolTunesEachSizeOverTheRule(t *testing.T) {
	want := map[string]struct {
		quantile float64
		window   int
	}{"superci-4cpu": {0.90, 30}, "superci-8cpu": {0.95, 30}}
	configs := map[string]Config{"deploy/override.json": shippedConfig(t)}
	routed, err := LoadConfig("deploy/override.routed.json")
	if err != nil {
		t.Fatal(err)
	}
	configs["deploy/override.routed.json"] = routed
	for name, c := range configs {
		for label, w := range want {
			if got := c.AutoPool.For(label); got.Quantile != w.quantile || got.WindowMinutes != w.window || got.DownAfterSeconds != 300 {
				t.Errorf("%s: %s follows %+v, want quantile %v over %d minutes, down after 300 s", name, label, got, w.quantile, w.window)
			}
		}
	}
	for _, body := range []string{
		`{"autopool": {"sizes": ["superci-8cpu"], "by_size": {"superci-4cpu": {"quantile": 0.9}}}}`,
		`{"autopool": {"sizes": ["superci-8cpu"], "by_size": {"superci-8cpu": {"quantile": 1.5}}}}`,
		`{"autopool": {"sizes": ["superci-8cpu"], "by_size": {"superci-8cpu": {"window_minutes": -1}}}}`,
	} {
		if _, err := loadOverride(t, body); err == nil {
			t.Fatalf("%s: loaded, want refused", body)
		}
	}
}

// At the soft cap a followed set launches only for the jobs superci already holds, none for its pool; past the hard
// stop it launches nothing and ends its idle pool. The rule goes on measuring, so the pool returns when the cap lifts.
func TestAFollowedPoolLaunchesNothingPastTheSoftCapAndHoldsNoneAtTheHardStop(t *testing.T) {
	now := time.Now().Add(-time.Hour)
	l, sets := shippedListener(t, now)
	d := sets["superci-4cpu"]
	arriveAt(d, 10, now)
	l.setPools(now)
	d.SetCapped(true)
	if _, _, cold := d.Plan(now); cold != 0 {
		t.Fatalf("capped, no job waiting: launched %d, want none for the pool", cold)
	}
	waitJob(d, "job-1", now)
	if _, _, cold := d.Plan(now); cold != 1 {
		t.Fatalf("capped, one job waiting: launched %d, want 1 for the job", cold)
	}
	d.SetCapped(false)
	l.setPools(now.Add(15 * time.Second))
	round, cold := d.Deficit(now.Add(15 * time.Second))
	if cold != 10 {
		t.Fatalf("cap lifted: launched %d more, want the pool's 10 (the job's arrival counts too; 11 asked at quantile 0.90, 1 already launching)", cold)
	}
	var got []*Machine
	for i := range cold {
		got = append(got, &Machine{ID: fmt.Sprintf("i-p%d", i), Set: "superci-4cpu", Region: "us-east-1", Launched: now, Dispatch: true, State: "running", Lifecycle: "on-demand"})
	}
	d.Launched(round, got, now.Add(15*time.Second))
	d.SetStopped(true)
	if _, n := d.Deficit(now.Add(20 * time.Second)); n != 0 {
		t.Fatalf("past the hard stop: launched %d, want none", n)
	}
	d.mu.Lock()
	d.surplus(now.Add(30*time.Second), 0)
	d.surplus(now.Add(51*time.Second), 0)
	left := d.live()
	d.mu.Unlock()
	if left != 1 {
		t.Fatalf("past the hard stop: %d machines left, want only the one launching for the job: the idle pool ends", left)
	}
}

// A restart adopts the old process's pool machines as running ones, and they count toward the followed pool: the new
// listener launches only what the pool still lacks.
func TestARestartsAdoptedPoolMachinesCountTowardTheFollowedPool(t *testing.T) {
	now := time.Now().Add(-time.Hour)
	var listed []*Machine
	for i := range 3 {
		listed = append(listed, &Machine{ID: fmt.Sprintf("i-old%d", i), Set: "superci-8cpu", Region: "us-east-1", Launched: now.Add(-5 * time.Minute),
			Dispatch: true, State: "running", Lifecycle: "on-demand", Round: "0old-7"})
	}
	l, sets := shippedListener(t, now, listed...)
	d := sets["superci-8cpu"]
	arriveAt(d, 5, now)
	l.setPools(now)
	if _, _, cold := d.Plan(now); cold != 2 {
		t.Fatalf("3 adopted, pool 5: launched %d, want the 2 it lacks", cold)
	}
}

// With draws off (POST /override draw=off) a followed set resumes nothing, even for a job that would wait, and its
// rule does not turn draws on again: the job's machine launches cold.
func TestAFollowedSetWithDrawsOffResumesNothingAndKeepsThemOff(t *testing.T) {
	now := time.Now()
	l, d := pinnedListener(t, now, "i-0h1", "i-0h2", "i-0h3", "i-0h4")
	off := false
	l.override("superci-4cpu", -1, -1, &off)
	arriveAt(d, 2, now.Add(-10*time.Second))
	waitJob(d, "job-1", now)
	l.setPools(now)
	resume, _, cold := d.Plan(now)
	if len(resume) != 0 || cold != 4 {
		t.Fatalf("draws off, one job waiting, pool 3 (its arrival counts too): resumed %d and launched %d cold, want none resumed and 4 cold", len(resume), cold)
	}
	l.setPools(now.Add(15 * time.Second))
	if d.mu.Lock(); !d.drawOff {
		d.mu.Unlock()
		t.Fatal("setPools turned draws on again")
	}
	d.mu.Unlock()
}

// A followed set's top-ups are a cold launch round like any other: on demand, with on_demand_weights on, they split by
// the region weights.
func TestAFollowedSetsTopUpsSplitByTheRegionWeights(t *testing.T) {
	now := time.Now().Add(-time.Hour)
	l, sets := shippedListener(t, now)
	d := sets["superci-8cpu"]
	arriveAt(d, 10, now)
	l.setPools(now)
	round, n := d.Deficit(now)
	if n != 10 {
		t.Fatalf("pool 10: deficit %d, want 10", n)
	}
	sf := odSet(t, "superci-8cpu", 7, 3, true, odRoomy("superci-8cpu"), odRoomy("superci-8cpu"))
	got := inRegion(sf.Launch(context.Background(), round, n, d.OnDemandRoom(l.cfg.OnDemand, n, now)))
	if got["us-east-1"] != 7 || got["us-east-2"] != 3 {
		t.Fatalf("10 top-ups at weights 7:3 started as %v, want 7 and 3", got)
	}
}

// The operator's pin stays the manual brake on the shipped config: POST /override?set=S&pool=N pins that one set over
// its rule, the other set goes on following, and pool=-1 returns the pinned one to its demand.
func TestAPinBrakesOneShippedSetAndTheOtherFollows(t *testing.T) {
	now := time.Now()
	l, sets := shippedListener(t, now)
	for _, d := range sets {
		arriveAt(d, 6, now.Add(-10*time.Second))
	}
	l.override("superci-4cpu", 40, -1, nil)
	if p4, p8 := sets["superci-4cpu"].Snapshot(now).Pool, sets["superci-8cpu"].Snapshot(now).Pool; p4 != 40 || p8 != 6 {
		t.Fatalf("superci-4cpu pinned to 40: pools 4cpu %d 8cpu %d, want 40 and need's 6", p4, p8)
	}
	l.override("superci-4cpu", -1, -1, nil)
	if p4 := sets["superci-4cpu"].Snapshot(now).Pool; p4 != 6 {
		t.Fatalf("pin dropped: superci-4cpu pool %d, want need's 6", p4)
	}
}
