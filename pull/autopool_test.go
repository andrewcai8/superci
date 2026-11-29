package main

import (
	"fmt"
	"net"
	"slices"
	"strings"
	"testing"
	"time"
)

// arriveAt puts n jobs' arrivals in the set's meter at at, as the dispatcher does for each job routed to it.
func arriveAt(st *DispatchSet, n int, at time.Time) {
	st.mu.Lock()
	defer st.mu.Unlock()
	for i := 0; i < n; i++ {
		st.arrive(at)
	}
}

var testFollow = AutoPoolRule{Sizes: []string{"superci-4cpu"}, Quantile: 1, WindowMinutes: 1, DownAfterSeconds: 600, DownStep: 0.25, DownEverySeconds: 60}

// A followed pool rises to what a burst asks on the tick it comes, and falls only once need has stayed below it for
// down_after, then by at most down_step of itself a down_every: a queue's tail and the gaps between a push's runs do
// not flap it. It never goes below need, nor above the hour's cap.
func TestAFollowedPoolRisesAtOnceAndFallsOnlyAfterItsHoldInSteps(t *testing.T) {
	t0 := time.Now()
	st := dispatchSet()
	arriveAt(st, 20, t0)
	at := func(d time.Duration) int { return st.Follow(t0.Add(d), testFollow, 0, 200) }
	if n := at(0); n != 20 {
		t.Fatalf("20 jobs at once: pool %d, want 20 at once", n)
	}
	for _, c := range []struct {
		at   time.Duration
		want int
		why  string
	}{
		{2 * time.Minute, 20, "need fell to 0 with the window: held"},
		{11*time.Minute + 59*time.Second, 20, "need below for 9 m 59 s: held"},
		{12 * time.Minute, 15, "need below for 10 m: a quarter off"},
		{12*time.Minute + 30*time.Second, 15, "30 s after a step: held"},
		{13 * time.Minute, 12, "a minute after: a quarter of 15 off (3)"},
		{14 * time.Minute, 9, "and again"},
	} {
		if n := at(c.at); n != c.want {
			t.Fatalf("at +%s: pool %d, want %d (%s)", c.at, n, c.want, c.why)
		}
	}
	arriveAt(st, 30, t0.Add(14*time.Minute+10*time.Second))
	if n := at(14*time.Minute + 15*time.Second); n != 30 {
		t.Fatalf("a burst of 30 after the fall: pool %d, want 30 at once", n)
	}
	if n := st.Follow(t0.Add(14*time.Minute+20*time.Second), testFollow, 0, 10); n != 10 {
		t.Fatalf("under a cap of 10: pool %d, want 10", n)
	}
	if n := st.Follow(t0.Add(14*time.Minute+25*time.Second), testFollow, 0, 200); n != 30 {
		t.Fatalf("the cap lifted within the window: pool %d, want need's 30 again", n)
	}
}

// Once the set has had no job for idle_after its pool is none at once: a machine idle that long costs more than the
// resume that replaces it, and with no job there is no flap to guard. The next job raises it again.
func TestAFollowedPoolIsNoneOnceItsSetHasBeenQuietForIdleAfter(t *testing.T) {
	t0 := time.Now()
	r := testFollow
	r.WindowMinutes, r.IdleAfterSeconds = 30, 300
	st := dispatchSet()
	arriveAt(st, 20, t0)
	if n := st.Follow(t0, r, 0, 200); n != 20 {
		t.Fatalf("pool %d, want 20", n)
	}
	if n := st.Follow(t0.Add(299*time.Second), r, 0, 200); n != 20 {
		t.Fatalf("4 m 59 s quiet: pool %d, want 20 held", n)
	}
	if n := st.Follow(t0.Add(301*time.Second), r, 0, 200); n != 0 {
		t.Fatalf("5 m 1 s quiet: pool %d, want none at once", n)
	}
	arriveAt(st, 1, t0.Add(400*time.Second))
	if n := st.Follow(t0.Add(400*time.Second), r, 0, 200); n != 20 {
		t.Fatalf("a job after the quiet: pool %d, want need over the window's 21 jobs (20)", n)
	}
}

// The hour's floor holds under a followed pool only while it has jobs to follow: no job in the window is a pool of 0
// whatever the floor says, as PoolTarget has it.
func TestAFollowedPoolsFloorHoldsOnlyWhileJobsCome(t *testing.T) {
	t0 := time.Now()
	r := testFollow
	r.DownAfterSeconds = 0
	st := dispatchSet()
	if n := st.Follow(t0, r, 5, 200); n != 0 {
		t.Fatalf("no job yet, floor 5: pool %d, want 0", n)
	}
	arriveAt(st, 1, t0)
	if n := st.Follow(t0, r, 5, 200); n != 5 {
		t.Fatalf("one job, floor 5: pool %d, want the floor", n)
	}
	if n := st.Follow(t0.Add(2*time.Minute), r, 5, 200); n != 4 {
		t.Fatalf("the window empty: pool %d, want 4: need is 0 and the floor off, so the pool steps down from 5", n)
	}
}

// A followed set takes autoscale's draw rule: only a job that would wait resumes a sleeper, and the pool's own top-ups
// launch cold. Its reserve is still hibernated: autopool does not touch it.
func TestAFollowedSetResumesOnlyForAWaitingJobAndKeepsItsReserve(t *testing.T) {
	now := time.Now()
	sleepers := []string{"i-0h1", "i-0h2", "i-0h3", "i-0h4"}
	st := hibDispatchSet(4, sleepers...)
	st.SetFollow(true, false)
	st.SetPool(2)
	if resume, _, n := st.Plan(now); len(resume) != 0 || n != 2 {
		t.Fatalf("no job waiting: resumed %d and launched %d cold, want the pool's 2 launched cold", len(resume), n)
	}
	st2 := hibDispatchSet(4, sleepers...)
	st2.SetFollow(true, false)
	st2.SetPool(2)
	waitJob(st2, "job-1", now)
	if resume, _, n := st2.Plan(now); len(resume) != 1 || n != 2 {
		t.Fatalf("a job waiting: resumed %d and launched %d cold, want 1 resumed for the job and the pool's 2 cold", len(resume), n)
	}
	if st2.backTarget() != 4 {
		t.Fatalf("reserve target %d, want hibernated (4): autopool sizes the running pool only", st2.backTarget())
	}
	st3 := hibDispatchSet(4, sleepers...)
	st3.SetFollow(true, false)
	st3.SetFollow(false, false)
	st3.SetPool(2)
	if resume, _, n := st3.Plan(now); len(resume) != 2 || n != 0 {
		t.Fatalf("autopool off again: resumed %d and launched %d cold, want main's whole deficit resumed", len(resume), n)
	}
}

// Shrinking a followed pool never ends a machine mid-job: surplus ends only machines with no job, booting or waiting,
// and desired counts every job waiting or running, so a pool of 0 under two running jobs ends the idle two and keeps
// the two at work.
func TestShrinkingAFollowedPoolNeverEndsAMachineWithAJob(t *testing.T) {
	now := time.Now()
	st := dispatchSet("i-0a", "i-0b", "i-0c", "i-0d")
	st.SetFollow(true, false)
	for _, id := range []string{"i-0a", "i-0b", "i-0c", "i-0d"} {
		conn, _ := net.Pipe()
		st.waiting(st.machines[id], &wire{conn: conn, done: make(chan struct{})}, now)
	}
	waitJob(st, "job-1", now)
	waitJob(st, "job-2", now)
	for i := 0; i < 2; i++ {
		s, m, mw := st.next(now)
		st.claimed(s, m, mw, "token")
	}
	var busy []string
	st.mu.Lock()
	for id, m := range st.machines {
		if m.session != nil {
			busy = append(busy, id)
		}
	}
	st.mu.Unlock()
	if len(busy) != 2 {
		t.Fatalf("%d machines took a job, want 2", len(busy))
	}
	st.SetPool(0)
	b := dispatchBounds{maxAge: 8 * time.Hour, life: 15 * time.Hour, job: 6 * time.Hour, window: 3 * time.Minute}
	st.Reconcile(now, b)
	end, _ := st.Reconcile(now.Add(30*time.Second), b)
	var ended []string
	for _, m := range end {
		ended = append(ended, m.ID)
		if slices.Contains(busy, m.ID) {
			t.Fatalf("the pool's fall to 0 ended %s, which runs a job", m.ID)
		}
	}
	if len(ended) != 2 {
		t.Fatalf("ended %v, want the 2 machines with no job", ended)
	}
}

// setPools sizes a set autopool names by its rule; a pin sets its pool over the rule, which goes on measuring under it,
// so dropping the pin returns at once to what demand asks. Its reserve stays hibernated.
func TestSetPoolsFollowsDemandAndAPinStillOverridesIt(t *testing.T) {
	now := time.Now()
	c, err := loadOverride(t, `{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "disk_mbps": 1000, "disk_iops": 4000,
		"types": ["m8azn.xlarge"], "on_demand": true, "dispatch": true, "hibernated": 180}}, "autopool": {"sizes": ["superci-4cpu"]}}`)
	if err != nil {
		t.Fatal(err)
	}
	var spec SetSpec
	for _, s := range c.Sets() {
		if s.Name == "superci-4cpu" {
			spec = s
		}
	}
	d := NewDispatchSet(spec, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	arriveAt(d, 3, now.Add(-10*time.Second))
	l := &Listener{cfg: c, pins: map[string]int{}, profiles: map[string]Profile{}, dsets: []*DispatchSet{d}}
	l.setPools(now)
	if snap := d.Snapshot(now); snap.Pool != 3 || !snap.Follow || snap.Auto || d.backTarget() != 180 {
		t.Fatalf("pool %d follow %v auto %v reserve %d, want need's 3, followed, not autoscaled, hibernated 180", snap.Pool, snap.Follow, snap.Auto, d.backTarget())
	}
	l.override("superci-4cpu", 40, -1, nil)
	if snap := d.Snapshot(now); snap.Pool != 40 {
		t.Fatalf("pinned: pool %d, want the pin 40", snap.Pool)
	}
	arriveAt(d, 7, now)
	l.setPools(now.Add(15 * time.Second))
	if snap := d.Snapshot(now); snap.Pool != 40 {
		t.Fatalf("pinned, 7 more jobs: pool %d, want the pin 40", snap.Pool)
	}
	l.override("superci-4cpu", -1, -1, nil)
	if snap := d.Snapshot(now); snap.Pool != 10 {
		t.Fatalf("pin dropped: pool %d, want need's 10 at once, measured under the pin", snap.Pool)
	}
	l.mu.Lock()
	l.cfg.AutoPool.Sizes = nil
	l.mu.Unlock()
	l.setPools(now.Add(30 * time.Second))
	if snap := d.Snapshot(now); snap.Follow {
		t.Fatal("autopool dropped from the config: the set still reads followed")
	}
}

// A followed pool is carried across a restart like a burst: the next listener holds it for its first window.
func TestARestartKeepsAFollowedPoolForItsFirstWindow(t *testing.T) {
	now := time.Now()
	r := testFollow
	r.WindowMinutes = 30
	old := dispatchSet()
	arriveAt(old, 12, now)
	if n := old.Follow(now, r, 0, 200); n != 12 {
		t.Fatalf("pool %d, want 12", n)
	}
	c := old.Carry(now, PoolRule{WindowMinutes: 30})
	fresh := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 100, Dispatch: true}, nil, []string{"us-east-1"}, now)
	fresh.Resume(c)
	if n := fresh.Follow(now.Add(time.Minute), r, 0, 200); n != 12 {
		t.Fatalf("after a restart: pool %d, want the carried 12", n)
	}
}

// autopool is off as built in, on for superci-8cpu in the shipped override with the replay's constants, and
// names only dispatch sizes with its constants in range.
func TestAutopoolIsOffAsBuiltInAndOnForSuperci8cpuAsShipped(t *testing.T) {
	c, err := LoadConfig("")
	if err != nil {
		t.Fatal(err)
	}
	if len(c.AutoPool.Sizes) != 0 {
		t.Fatalf("built-in autopool names %v, want none", c.AutoPool.Sizes)
	}
	s := shippedConfig(t)
	if got := s.AutoPool.Sizes; !slices.Equal(got, []string{"superci-8cpu"}) {
		t.Fatalf("shipped autopool names %v, want superci-8cpu alone (superci-4cpu keeps its pin: README, The running pool follows demand)", got)
	}
	r := s.AutoPool
	if r.Quantile != 0.95 || r.WindowMinutes != 30 || r.DownAfterSeconds != 900 || r.DownStep != 0.25 || r.DownEverySeconds != 60 || r.IdleAfterSeconds != 0 {
		t.Fatalf("shipped autopool %+v, want the replay's: quantile 0.95, window 30 m, down after 900 s by 25%% a 60 s, no idle_after", r)
	}
	if len(s.Auto.Sizes) != 0 {
		t.Fatalf("shipped autoscale names %v: autopool ships alone (README, The running pool follows demand)", s.Auto.Sizes)
	}
	for _, body := range []string{
		`{"autopool": {"sizes": ["superci-2cpu"]}}`,
		`{"autopool": {"sizes": ["superci-9cpu"]}}`,
		`{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}}, "autopool": {"sizes": ["superci-4cpu"], "quantile": 0}}`,
		`{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}}, "autopool": {"sizes": ["superci-4cpu"], "down_step": 1.5}}`,
		`{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}}, "autopool": {"sizes": ["superci-4cpu"], "window_minutes": 0}}`,
	} {
		if _, err := loadOverride(t, body); err == nil || !strings.Contains(err.Error(), "autopool") {
			t.Fatalf("%s: %v, want refused", body, err)
		}
	}
}

// A followed set's pool keeps measuring under a pin: one whose demand has fallen while pinned has stepped down by the
// time the pin is dropped, rather than starting its hold then.
func TestARuleMeasuredUnderAPinHasFallenWhenThePinIsDropped(t *testing.T) {
	t0 := time.Now()
	c, err := loadOverride(t, `{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}},
		"autopool": {"sizes": ["superci-4cpu"], "window_minutes": 1, "down_after_seconds": 60}}`)
	if err != nil {
		t.Fatal(err)
	}
	var d *DispatchSet
	for _, s := range c.Sets() {
		if s.Name == "superci-4cpu" {
			d = NewDispatchSet(s, nil, []string{"us-east-1"}, t0.Add(-time.Hour))
		}
	}
	arriveAt(d, 10, t0.Add(-10*time.Second))
	l := &Listener{cfg: c, pins: map[string]int{"superci-4cpu": 40}, profiles: map[string]Profile{}, dsets: []*DispatchSet{d}}
	for _, at := range []time.Duration{0, 2 * time.Minute, 3*time.Minute + time.Second, 4*time.Minute + 2*time.Second} {
		l.setPools(t0.Add(at))
		if snap := d.Snapshot(t0); snap.Pool != 40 {
			t.Fatalf("pinned at +%s: pool %d, want the pin 40", at, snap.Pool)
		}
	}
	l.mu.Lock()
	delete(l.pins, "superci-4cpu")
	l.mu.Unlock()
	l.setPools(t0.Add(4*time.Minute + 10*time.Second))
	if snap := d.Snapshot(t0); snap.Pool != 6 {
		t.Fatalf("pin dropped after its demand fell: pool %d, want 6 (10 less two steps of 25%% taken under the pin)", snap.Pool)
	}
}

// A size whose pool follows demand keeps the reserve it is configured with: autopool sets no reserve, so a profile
// that would size superci-4cpu's sleepers at 105 does not shrink its hibernated 300 unless autoscale.sizes names it.
func TestAFollowedSizeKeepsItsConfiguredReserve(t *testing.T) {
	now := time.Now()
	c, err := loadOverride(t, `{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "disk_mbps": 1000, "disk_iops": 4000,
		"types": ["m8azn.xlarge"], "on_demand": true, "dispatch": true, "hibernated": 300}}, "autopool": {"sizes": ["superci-4cpu"]}}`)
	if err != nil {
		t.Fatal(err)
	}
	var spec SetSpec
	for _, s := range c.Sets() {
		if s.Name == "superci-4cpu" {
			spec = s
		}
	}
	d := NewDispatchSet(spec, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	arriveAt(d, 3, now.Add(-10*time.Second))
	var p Profile
	for h := range p.Known {
		p.Known[h], p.Floor[h], p.Reserve[h] = true, 33, 105
	}
	l := &Listener{cfg: c, pins: map[string]int{}, profiles: map[string]Profile{"superci-4cpu": p}, dsets: []*DispatchSet{d}}
	l.setPools(now)
	if snap := d.Snapshot(now); snap.Pool != 3 || !snap.Follow || snap.Auto || d.backTarget() != 300 {
		t.Fatalf("pool %d follow %v auto %v reserve %d, want need's 3, followed, not autoscaled, and hibernated's 300", snap.Pool, snap.Follow, snap.Auto, d.backTarget())
	}
	if s := shippedConfig(t); s.Auto.On("superci-4cpu") {
		t.Fatal("the shipped config names superci-4cpu in autoscale.sizes, whose profile reserve would undo its hibernated")
	}
}

// #109's drawable is the one rule for what Draw resumes and what /state counts, and a followed set's draw rule (toResume)
// only says how many. With more jobs waiting than sleepers it may draw, a followed set resumes exactly the drawable
// ones: none of a pool cooling for capacity, none past its age.
func TestAFollowedSetResumesOnlyWhatDrawableAllowsAndTheSnapshotCountsTheSame(t *testing.T) {
	now := time.Now()
	st := NewDispatchSet(SetSpec{Name: "superci-8cpu", Label: "superci-8cpu", Max: 100, Dispatch: true, Hibernated: 6, Types: []string{"m8a.2xlarge"}},
		nil, []string{"us-east-1"}, now.Add(-time.Hour))
	var listed []*Machine
	add := func(n int, az string, born time.Time) {
		for range n {
			listed = append(listed, &Machine{ID: fmt.Sprintf("i-0fd%02d", len(listed)), Set: "superci-8cpu", Region: "us-east-1", AZ: az, Type: "m8a.2xlarge",
				Launched: now.Add(-10 * time.Minute), Born: born, Dispatch: true, Hib: true, RootGB: 64, State: "stopped", Lifecycle: "on-demand"})
		}
	}
	add(2, "us-east-1a", now.Add(-10*time.Minute))
	add(2, "us-east-1b", now.Add(-10*time.Minute)) // its pool cools below
	add(1, "us-east-1a", now.Add(-9*time.Hour))    // past any limit under max_age_hours 8
	st.Seen("us-east-1", listed, now, now)
	st.mu.Lock()
	st.coolPool(iceKey("us-east-1", "us-east-1b", "m8a.2xlarge"), now)
	st.mu.Unlock()
	st.SetFollow(true, false)
	st.SetPool(0)
	for i := range 5 {
		waitJob(st, fmt.Sprintf("job-%d", i), now)
	}
	if snap := st.Snapshot(now); snap.Asleep != 5 || snap.Drawable != 2 || !snap.Follow {
		t.Fatalf("snapshot: asleep %d drawable %d follow %v, want 5 asleep, 2 drawable, followed", snap.Asleep, snap.Drawable, snap.Follow)
	}
	resume := st.Draw(now)
	if len(resume) != 2 {
		t.Fatalf("Draw resumed %d with 5 jobs waiting, want the 2 the snapshot calls drawable", len(resume))
	}
	for _, m := range resume {
		if m.AZ == "us-east-1b" || m.Born.Before(now.Add(-time.Hour)) {
			t.Errorf("Draw resumed %s in %s born %s: of the cooling pool or past its age", m.ID, m.AZ, m.Born.Format(time.RFC3339))
		}
	}
}

// A step down never takes the pool below need: with need still between the stepped value and the pool, the pool lands
// on need, not on the step (max(need, target-step), autopool.go).
func TestAFollowedPoolStepsDownToNeedAndNoFurtherWhenNeedIsAboveTheStep(t *testing.T) {
	t0 := time.Now()
	st := dispatchSet()
	arriveAt(st, 20, t0)
	at := func(d time.Duration) int { return st.Follow(t0.Add(d), testFollow, 0, 200) }
	if n := at(0); n != 20 {
		t.Fatalf("20 jobs at once: pool %d, want 20", n)
	}
	if n := at(2 * time.Minute); n != 20 {
		t.Fatalf("need fell to 0 with the window: pool %d, want 20 held", n)
	}
	arriveAt(st, 17, t0.Add(11*time.Minute+50*time.Second))
	if n := at(11*time.Minute + 55*time.Second); n != 20 {
		t.Fatalf("need below the pool for 9 m 55 s: pool %d, want 20 held", n)
	}
	// A quarter of 20 is 5, so the step lands on 15, below need's 17: the pool stops at 17.
	if n := at(12 * time.Minute); n != 17 {
		t.Fatalf("a step of 5 from 20 with need 17: pool %d, want need's 17", n)
	}
}
