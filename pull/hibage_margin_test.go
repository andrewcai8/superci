package main

import (
	"fmt"
	"testing"
	"time"
)

// The #99 review's findings on the maximum age: a resumed machine must not be ended idle by Reconcile's age bound, a
// release that breaks hibernation must not drain the sleepers that work, a restart must not open a fresh ending window, and
// Draw must not assess a machine again at every comparison of its sort.

// A sleeper's LaunchTime is its launch, as a machine launched here has it: Reconcile's "waited past its age" (max_age_hours
// 8 in production) reads it, so it reads the sleeper's age.
func sleeper(id string, now time.Time, age time.Duration) *Machine {
	m := asleepAged(id, now, age)
	m.Launched = m.Born
	return m
}

// Review blocker: a sleeper resumed just under its limit joins the running pool and waits for a job; Reconcile ends it idle
// the moment its age passes max_age_hours. The limit leaves room for the resume and the longest a machine waits idle (the
// agent's wait window, 900 s): no machine resumed within its limit is ended by that bound before it has waited that long.
func TestAResumedSleeperIsNotEndedIdleByTheMaxAgeBoundBeforeItHasWaitedItsWindow(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	b := dispatchBounds{maxAge: 8 * time.Hour, life: 9 * time.Hour, job: time.Hour, window: time.Minute}
	waited := resumeLate + 15*time.Minute // the resume, then the agent's wait window
	worst := time.Duration(0)
	for i := range 2000 {
		id := fmt.Sprintf("i-%017x", i)
		lim := hibLimitWithin(id, 8*time.Hour)
		st := agedSet(3, now, sleeper(id, now, lim-time.Second))
		st.SetMaxAge(func() time.Duration { return 8 * time.Hour })
		st.SetPool(1)
		if resume, _, _ := st.Plan(now); len(resume) != 1 {
			t.Fatalf("%s at age %v (limit %v) resumed %d, want 1", id, lim-time.Second, lim, len(resume))
		}
		st.mu.Lock()
		st.machines[id].phase = mWaiting // it asked /work: idle in the running pool
		st.mu.Unlock()
		at := now.Add(waited - 2*time.Second)
		st.Reconcile(at, b)
		if phaseOf(st, id) == mEnding {
			t.Fatalf("%s resumed at age %v (limit %v) was ended idle %v later: %q", id, lim-time.Second, lim, waited-2*time.Second, whyOf(st, id))
		}
		worst = max(worst, lim)
	}
	t.Logf("the latest limit of 2000 ids at max_age_hours 8 is %v", worst)
}

// Review should-fix: a release whose template cannot hibernate marks every sleeper stale and opens the breaker, which stops
// the refill; the endings of stale sleepers must stop with it, or the pool that works is drained. Only the sleepers' own age
// ends them then.
func TestAReleaseThatCannotHibernateKeepsTheOldSleepersUntilTheirAge(t *testing.T) {
	const h = 60 // cap 2 a minute
	now := ageT0.Add(30 * time.Hour)
	var listed []*Machine
	for i := range h {
		m := asleepAged(fmt.Sprintf("i-0old%02d", i), now, time.Hour)
		m.Image = "ami-old"
		listed = append(listed, m)
	}
	aged := asleepAged("i-0aged", now, 20*time.Hour)
	aged.Image = "ami-old"
	listed[0] = aged
	st := agedSet(h, now, listed...)
	bnds := dispatchBounds{maxAge: 100 * time.Hour, life: 100 * time.Hour, job: time.Hour, window: 3 * time.Minute}
	refused := func(ids []*Machine) map[string]error {
		out := map[string]error{}
		for _, m := range ids {
			out[m.ID] = apiErr("UnsupportedHibernationConfiguration")
		}
		return out
	}
	seq := 0
	for at := now; at.Before(now.Add(25 * time.Minute)); at = at.Add(15 * time.Second) {
		st.Plan(at)
		st.Reconcile(at, bnds)
		if round, n := st.BackDeficit(at); n > 0 {
			var got []*Machine
			for range n {
				seq++
				got = append(got, &Machine{ID: fmt.Sprintf("i-0new%03d", seq), Set: "superci-4cpu", Region: sleepsAt, Type: "m8azn.xlarge", Launched: at, Born: at,
					Hib: true, Image: "ami-new", Template: "3", Lifecycle: "on-demand"})
			}
			st.LaunchedBack(round, got, at)
			st.mu.Lock()
			for _, m := range got {
				st.machines[m.ID].phase = mHibernating // it asked /work, and EC2 refuses to hibernate it
			}
			st.mu.Unlock()
			st.Parked(at, got, refused(got))
		}
	}
	c := st.TakeCounts()
	if c.ExpiredAge != 1 {
		t.Fatalf("counts %+v, want the one past its age ended and no more", c)
	}
	if limit := hibProbe + hibExpireCap(h); c.ExpiredImage > limit {
		t.Fatalf("%d old sleepers were ended for the release before the breaker stopped it, want at most %d (the failures that open it, and those in flight)", c.ExpiredImage, limit)
	}
	asleep := 0
	for _, m := range st.machines {
		if m.phase == mHibernated {
			asleep++
		}
	}
	if want := h - 1 - c.ExpiredImage; asleep != want || asleep < h-1-hibProbe-hibExpireCap(h) {
		t.Fatalf("%d asleep, want %d: a release that cannot hibernate must leave the old pool alone", asleep, want)
	}
}

// Review should-fix: the cap's window is in memory, so a restart began a fresh one. Nothing is ended in the first minute
// of a set's life, so a crash loop ends at most a cap in any minute.
func TestNoSleeperIsExpiredInTheFirstMinuteAfterAStart(t *testing.T) {
	start := ageT0.Add(30 * time.Hour)
	st := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 1000, Dispatch: true, Hibernated: 30}, nil, []string{sleepsAt}, start)
	st.Seen(sleepsAt, []*Machine{asleepAged("i-0a", start, 20*time.Hour), asleepAged("i-0b", start, 21*time.Hour)}, start, start)
	st.Plan(start.Add(30 * time.Second))
	if phaseOf(st, "i-0a") == mEnding || phaseOf(st, "i-0b") == mEnding {
		t.Fatalf("a sleeper was ended %v after the set started: its cap window began empty", 30*time.Second)
	}
	st.Plan(start.Add(61 * time.Second))
	if phaseOf(st, "i-0b") != mEnding || whyOf(st, "i-0b") != pastAge {
		t.Fatalf("after the minute the most overdue is %v (%q), want ended for its age", phaseOf(st, "i-0b"), whyOf(st, "i-0b"))
	}
}

// Review nit: Draw assessed a machine (a hash and a lock) at every comparison of its sort. It does once each.
func TestDrawAssessesEachSleeperOnce(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	var listed []*Machine
	for i := range 240 {
		listed = append(listed, asleepAged(fmt.Sprintf("i-%017x", i), now, time.Hour+time.Duration(i)*time.Second))
	}
	st := agedSet(240, now, listed...)
	calls := 0
	st.pins = func(string, string) (string, string) { calls++; return "ami-new", "3" }
	st.SetPool(100)
	if resume, _, _ := st.Plan(now); len(resume) != 100 {
		t.Fatalf("resumed %d, want 100", len(resume))
	}
	// expireAsleep assesses every machine once and Draw each once more: nothing is assessed per comparison.
	if calls > 2*240 {
		t.Fatalf("%d assessments of 240 sleepers in one tick, want at most 480", calls)
	}
}

// A new release is given a probe before the pool is turned over: until a machine of it is asleep, no more than hibProbe of
// the old sleepers are ended for it (their replacements are the probe). Once one sleeps, the cap alone applies.
func TestANewReleaseIsGivenAProbeBeforeThePoolIsTurnedOver(t *testing.T) {
	const h = 60 // cap 2 a minute
	now := ageT0.Add(30 * time.Hour)
	var listed []*Machine
	for i := range h {
		m := asleepAged(fmt.Sprintf("i-0old%02d", i), now, time.Hour)
		m.Image = "ami-old"
		listed = append(listed, m)
	}
	st := agedSet(h, now, listed...)
	bnds := dispatchBounds{maxAge: 100 * time.Hour, life: 100 * time.Hour, job: time.Hour, window: 3 * time.Minute}
	seq := 0
	var fresh []string
	run := func(until time.Time, at time.Time) time.Time {
		for ; at.Before(until); at = at.Add(15 * time.Second) {
			st.Plan(at)
			st.Reconcile(at, bnds)
			if round, n := st.BackDeficit(at); n > 0 {
				var got []*Machine
				for range n {
					seq++
					id := fmt.Sprintf("i-0new%03d", seq)
					fresh = append(fresh, id)
					got = append(got, &Machine{ID: id, Set: "superci-4cpu", Region: sleepsAt, Type: "m8azn.xlarge", Launched: at, Born: at,
						Hib: true, Image: "ami-new", Template: "3", Lifecycle: "on-demand"})
				}
				st.LaunchedBack(round, got, at) // booting: not asleep for a while yet
			}
		}
		return at
	}
	at := run(now.Add(5*time.Minute), now)
	if c := st.TakeCounts(); c.ExpiredImage > hibProbe {
		t.Fatalf("%d old sleepers were ended for a release none of whose machines has slept, want at most the probe's %d", c.ExpiredImage, hibProbe)
	}
	st.mu.Lock()
	st.machines[fresh[0]].phase = mHibernated // the new release's first machine is asleep
	st.mu.Unlock()
	run(at.Add(2*time.Minute), at)
	if c := st.TakeCounts(); c.ExpiredImage < 2*hibExpireCap(h) {
		t.Fatalf("%d old sleepers were ended in the 2 minutes after the new release slept, want the cap's %d a minute", c.ExpiredImage, hibExpireCap(h))
	}
}
