package main

import (
	"testing"
	"time"
)

// A listener restart (every release) finds the hibernated pool's refills of the old process still running: booting,
// hydrating, or waiting out EC2's not-ready window before their hibernation. Nov 29 02:26Z: adopted as running pool
// machines, 135 came to /work and sat idle while BackDeficit launched 135 more. These tests restart into a set whose
// first listing shows such machines beside the cases the rule must leave alone.

// restartedSet is a new process's set keeping hibernated machines, after its first complete listing of us-east-1.
func restartedSet(hibernated int, now time.Time, listed ...*Machine) *DispatchSet {
	st := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 100, Dispatch: true, Hibernated: hibernated}, nil, []string{"us-east-1"}, now)
	st.Seen("us-east-1", listed, now, now)
	return st
}

// poolListed is a hibernated pool's machine as EC2 lists it: started at launch (LaunchTime), its root attached at born
// (zero: the listing showed no root volume), in state.
func poolListed(id, state string, launch, born time.Time) *Machine {
	return &Machine{ID: id, Set: "superci-4cpu", Region: "us-east-1", Launched: launch, Born: born, Dispatch: true, Hib: true, RootGB: 64,
		State: state, Lifecycle: "on-demand", Round: "0old-hib-7"}
}

// refillListed is a refill of the old process, never resumed: its LaunchTime is its first launch, so its root was
// attached the same moment (a second later here).
func refillListed(id, state string, now time.Time) *Machine {
	launch := now.Add(-90 * time.Second)
	return poolListed(id, state, launch, launch.Add(time.Second))
}

// sleeperListed is a machine asleep for the pool, first launched 20 minutes ago.
func sleeperListed(id string, now time.Time) *Machine {
	born := now.Add(-20 * time.Minute)
	return poolListed(id, "stopped", born, born)
}

// handedBefore hands a job to machine in an old process sharing store, then ends that process: the claim stays.
func handedBefore(t *testing.T, store *fakeS3, machine, job string) (token string) {
	t.Helper()
	old := startDispatcher(t, store, identityTags(), dispatchSet(machine))
	_, _, token = handOne(t, old, machine, job)
	old.d.Close()
	old.srv.Close()
	return token
}

func backOf(st *DispatchSet, id string) bool {
	st.mu.Lock()
	defer st.mu.Unlock()
	return st.machines[id].back
}

func jobsWaiting(st *DispatchSet) int { st.mu.Lock(); defer st.mu.Unlock(); return len(st.queue) }

func backLiveOf(st *DispatchSet) int { st.mu.Lock(); defer st.mu.Unlock(); return st.backLive() }

func parkIDs(st *DispatchSet) map[string]bool {
	out := map[string]bool{}
	for _, m := range st.TakeParks(time.Now().Add(time.Hour)) {
		out[m.ID] = true
	}
	return out
}

// 1. In-flight refills (running, never resumed, no job) are the pool's: BackDeficit launches none for them, and each
// parks when it reaches /work, even with a job waiting. A refill whose job reattaches after the restart is no refill.
func TestARestartAdoptsItsInFlightRefillsAsRefillsThatParkAndRelaunchesNone(t *testing.T) {
	now := time.Now()
	store := &fakeS3{objects: map[string]string{}}
	token := handedBefore(t, store, "i-0r9", jobA) // a refill that took a job waiting when it came to /work
	st := restartedSet(5, now, sleeperListed("i-0s1", now), sleeperListed("i-0s2", now),
		refillListed("i-0r1", "running", now), refillListed("i-0r2", "running", now), refillListed("i-0r3", "pending", now),
		refillListed("i-0r9", "running", now))
	p := startDispatcher(t, store, identityTags(), st)
	if m := p.machine(t, "i-0r9", resumeHeader, "i-0r9."+token); m.code != 101 {
		t.Fatalf("the refill that holds a job rejoined it with %d, want 101", m.code)
	}
	waitUntil(t, "i-0r9 rejoins its job", func() bool { return phaseOf(st, "i-0r9") == mClaimed }) // 101 is written before the rejoin
	if backOf(st, "i-0r9") {
		t.Fatal("the machine holding a job is still a refill of the pool")
	}
	if _, n := st.BackDeficit(now); n != 0 {
		t.Fatalf("the restart launched %d refills, want none: 2 asleep and 3 in flight are the pool of 5", n)
	}
	shim := p.shim(t)
	shim.sendJob(jobMessage(jobB, 8, "unit"))
	waitUntil(t, "the job waits", func() bool { return jobsWaiting(st) == 1 })
	for _, id := range []string{"i-0r1", "i-0r2", "i-0r3"} {
		if m := p.machine(t, id); m.code != 101 {
			t.Fatalf("%s's /work got %d", id, m.code)
		}
		waitUntil(t, id+" parks", func() bool { return phaseOf(st, id) == mHibernating })
	}
	if idleMachines(st) != 0 || jobsWaiting(st) != 1 {
		t.Fatalf("idle %d, jobs waiting %d: an adopted refill took the job", idleMachines(st), jobsWaiting(st))
	}
	if parks := parkIDs(st); len(parks) != 3 || !parks["i-0r1"] || !parks["i-0r2"] || !parks["i-0r3"] {
		t.Fatalf("hibernations asked %v, want the three refills", parks)
	}
	if _, n := st.BackDeficit(now); n != 0 {
		t.Fatalf("the pool launched %d once its refills parked", n)
	}
}

// 2. A sleeper the old process resumed (LaunchTime well after its root's attach) is no refill, with a job or without:
// it is never parked. A fresh refill in the same listing is.
func TestARestartLeavesASleeperTheOldProcessResumedOutOfTheRefills(t *testing.T) {
	now := time.Now()
	store := &fakeS3{objects: map[string]string{}}
	token := handedBefore(t, store, "i-0w9", jobA)
	resumed := func(id string) *Machine {
		return poolListed(id, "running", now.Add(-30*time.Second), now.Add(-40*time.Minute))
	}
	st := restartedSet(5, now, resumed("i-0w1"), resumed("i-0w9"), refillListed("i-0r1", "running", now))
	p := startDispatcher(t, store, identityTags(), st)
	if backOf(st, "i-0w1") || backOf(st, "i-0w9") {
		t.Fatal("a resumed sleeper was adopted as a refill")
	}
	if m := p.machine(t, "i-0w9", resumeHeader, "i-0w9."+token); m.code != 101 {
		t.Fatalf("the resumed sleeper's job rejoined with %d, want 101", m.code)
	}
	_ = p.machine(t, "i-0w1")
	waitUntil(t, "i-0w1 waits", func() bool { return phaseOf(st, "i-0w1") == mWaiting })
	waitUntil(t, "i-0w9 rejoins its job", func() bool { return phaseOf(st, "i-0w9") == mClaimed })
	if backOf(st, "i-0w9") {
		t.Fatal("the resumed sleeper with a job became a refill of the pool")
	}
	if parks := parkIDs(st); parks["i-0w1"] || parks["i-0w9"] {
		t.Fatalf("a resumed sleeper was put to hibernate: %v", parks)
	}
	if !backOf(st, "i-0r1") {
		t.Fatal("the fresh refill beside them was adopted as a running pool machine")
	}
}

// 3. A refill whose hibernation the old process asked and EC2 took, still listed running (before stopping): it parks,
// never handed a job, and the listings that show it stopping and stopped move it to hibernating and asleep, whether
// or not it came to /work in between.
func TestARefillWhoseHibernationWasTakenBeforeTheRestartIsNeverHandedAJob(t *testing.T) {
	now := time.Now()
	st := restartedSet(5, now, refillListed("i-0r1", "running", now), refillListed("i-0r2", "running", now))
	p := startDispatcher(t, &fakeS3{objects: map[string]string{}}, identityTags(), st)
	shim := p.shim(t)
	shim.sendJob(jobMessage(jobA, 7, "unit"))
	waitUntil(t, "the job waits", func() bool { return jobsWaiting(st) == 1 })
	_ = p.machine(t, "i-0r1") // its agent asks again before EC2 shows it stopping
	waitUntil(t, "i-0r1 parks or pairs", func() bool { return phaseOf(st, "i-0r1") != mBooting })
	if ph := phaseOf(st, "i-0r1"); ph != mHibernating || jobsWaiting(st) != 1 {
		t.Fatalf("i-0r1 is %v with %d jobs waiting, want parked and the job still waiting: it is going to sleep", ph, jobsWaiting(st))
	}
	at := now.Add(10 * time.Second)
	st.Seen("us-east-1", []*Machine{refillListed("i-0r1", "stopping", now), refillListed("i-0r2", "stopping", now)}, at, at)
	if a, b := phaseOf(st, "i-0r1"), phaseOf(st, "i-0r2"); a != mHibernating || b != mHibernating {
		t.Fatalf("listed stopping: i-0r1 %v, i-0r2 %v, want both hibernating", a, b)
	}
	at = at.Add(20 * time.Second)
	st.Seen("us-east-1", []*Machine{refillListed("i-0r1", "stopped", now), refillListed("i-0r2", "stopped", now)}, at, at)
	if a, b := phaseOf(st, "i-0r1"), phaseOf(st, "i-0r2"); a != mHibernated || b != mHibernated {
		t.Fatalf("listed stopped: i-0r1 %v, i-0r2 %v, want both asleep", a, b)
	}
	if jobsWaiting(st) != 1 {
		t.Fatal("the job was handed to a machine going to sleep")
	}
}

// 4. A pool machine whose root attach the listing does not show has an unknown resume state: it is a running pool
// machine, as before, and never parked. A fresh refill in the same listing is parked.
func TestARestartAdoptsAPoolMachineWithAnUnknownBirthAsARunningMachine(t *testing.T) {
	now := time.Now()
	st := restartedSet(5, now, poolListed("i-0u1", "running", now.Add(-time.Minute), time.Time{}),
		poolListed("i-0u2", "pending", now.Add(-time.Minute), time.Time{}), refillListed("i-0r1", "running", now))
	p := startDispatcher(t, &fakeS3{objects: map[string]string{}}, identityTags(), st)
	if backOf(st, "i-0u1") || backOf(st, "i-0u2") {
		t.Fatal("a pool machine with an unknown birth was adopted as a refill")
	}
	_ = p.machine(t, "i-0u1")
	waitUntil(t, "i-0u1 waits", func() bool { return phaseOf(st, "i-0u1") == mWaiting })
	_ = p.machine(t, "i-0r1")
	waitUntil(t, "i-0r1 leaves booting", func() bool { return phaseOf(st, "i-0r1") != mBooting })
	if ph := phaseOf(st, "i-0r1"); ph != mHibernating {
		t.Fatalf("the fresh refill beside it is %v at /work, want parked", ph)
	}
}

// 5. The reserve counts the adopted refills once, booting until they park and asleep only once EC2 lists them
// stopped: backLive, the snapshot's back_booting, parking and asleep, and drawable.
func TestTheReserveCountsAdoptedRefillsOnceAndAsleepOnlyWhenListedStopped(t *testing.T) {
	now := time.Now()
	st := restartedSet(6, now, sleeperListed("i-0s1", now), sleeperListed("i-0s2", now),
		refillListed("i-0r1", "running", now), refillListed("i-0r2", "running", now), refillListed("i-0r3", "running", now))
	check := func(when string, booting, parking, asleep int) {
		t.Helper()
		s := st.Snapshot(now)
		if s.BackBooting != booting || s.Parking != parking || s.Asleep != asleep || s.Drawable != asleep || s.Live != 0 || backLiveOf(st) != 5 {
			t.Fatalf("%s: back_booting %d parking %d asleep %d drawable %d live %d backLive %d, want %d, %d, %d, %d, 0 and 5", when,
				s.BackBooting, s.Parking, s.Asleep, s.Drawable, s.Live, backLiveOf(st), booting, parking, asleep, asleep)
		}
	}
	check("after the restart's listing", 3, 0, 2)
	p := startDispatcher(t, &fakeS3{objects: map[string]string{}}, identityTags(), st)
	_ = p.machine(t, "i-0r1")
	waitUntil(t, "i-0r1 leaves booting", func() bool { return phaseOf(st, "i-0r1") != mBooting })
	check("once i-0r1 parks", 2, 1, 2)
	at := now.Add(30 * time.Second)
	st.Seen("us-east-1", []*Machine{sleeperListed("i-0s1", now), sleeperListed("i-0s2", now), refillListed("i-0r1", "stopped", now),
		refillListed("i-0r2", "stopping", now), refillListed("i-0r3", "running", now)}, at, at)
	check("listed i-0r1 stopped and i-0r2 stopping", 1, 1, 3)
}

// 6. The pool turned off (hibernated 0, or past the hard stop) at the restart: backSurplus ends no adopted refill. One
// holding a job of the process before has not reconnected yet, and ending it answers its resume with 410 and loses the
// job. A job's reattach takes it out of the reserve; a refill that parks is trimmed from then on.
func TestAPoolTurnedOffAtTheRestartEndsNoAdoptedRefillBeforeItParksOrItsJobReattaches(t *testing.T) {
	now := time.Now()
	store := &fakeS3{objects: map[string]string{}}
	token := handedBefore(t, store, "i-0r9", jobA)
	st := restartedSet(0, now, refillListed("i-0r9", "running", now), refillListed("i-0r1", "running", now), sleeperListed("i-0s1", now))
	p := startDispatcher(t, store, identityTags(), st)
	st.Reconcile(now, bounds)
	if ph, why := phaseOf(st, "i-0r9"), whyOf(st, "i-0r9"); ph != mBooting {
		t.Fatalf("the refill holding a job is %v (%q) after a tick of a set with no pool, want booting: its agent has not reconnected", ph, why)
	}
	if ph := phaseOf(st, "i-0r1"); ph != mBooting {
		t.Fatalf("the refill still booting is %v after a tick of a set with no pool, want booting", ph)
	}
	if ph := phaseOf(st, "i-0s1"); ph != mEnding {
		t.Fatalf("the sleeper of a set with no pool is %v, want ending: turning a pool off strands none", ph)
	}
	if m := p.machine(t, "i-0r9", resumeHeader, "i-0r9."+token); m.code != 101 {
		t.Fatalf("the refill that holds a job rejoined it with %d, want 101", m.code)
	}
	waitUntil(t, "i-0r9 rejoins its job", func() bool { return phaseOf(st, "i-0r9") == mClaimed })
	st.Reconcile(now, bounds)
	if ph := phaseOf(st, "i-0r9"); ph != mClaimed || backOf(st, "i-0r9") {
		t.Fatalf("after its job reattached i-0r9 is %v, back %v, want claimed and out of the reserve", ph, backOf(st, "i-0r9"))
	}
	if m := p.machine(t, "i-0r1"); m.code != 101 {
		t.Fatalf("i-0r1's /work got %d", m.code)
	}
	waitUntil(t, "i-0r1 parks", func() bool { return phaseOf(st, "i-0r1") == mHibernating })
	st.Reconcile(now, bounds)
	if ph := phaseOf(st, "i-0r1"); ph != mEnding {
		t.Fatalf("the refill that parked is %v in a set with no pool, want ending: a parked machine is the pool's surplus", ph)
	}
}

// 7. The adopted refills are out of the reserve's excess too: 2 asleep and 1 refill in flight against a target of 1 end
// one sleeper, never the refill.
func TestAdoptedRefillsAreNotCountedInTheReservesExcess(t *testing.T) {
	now := time.Now()
	st := restartedSet(1, now, sleeperListed("i-0s1", now), sleeperListed("i-0s2", now), refillListed("i-0r1", "running", now))
	st.Reconcile(now, bounds)
	ends := 0
	for _, id := range []string{"i-0s1", "i-0s2", "i-0r1"} {
		if phaseOf(st, id) == mEnding {
			ends++
			if id == "i-0r1" {
				t.Fatal("the surplus ended the refill in flight")
			}
		}
	}
	if ends != 1 {
		t.Fatalf("%d machines ended, want 1: 2 asleep against a target of 1 leaves one over, whatever is in flight", ends)
	}
}

// 8. A job-holding refill's plain /work (no resume header) is answered 410 by its claim, so it is never parked or
// queued, and the isolation of a refill that holds a job rests on it.
func TestAJobHoldingRefillsPlainWorkIsRefusedAndItStaysOutOfTheQueue(t *testing.T) {
	now := time.Now()
	store := &fakeS3{objects: map[string]string{}}
	_ = handedBefore(t, store, "i-0r9", jobA)
	st := restartedSet(5, now, refillListed("i-0r9", "running", now))
	p := startDispatcher(t, store, identityTags(), st)
	if m := p.machine(t, "i-0r9"); m.code != 410 {
		t.Fatalf("the job-holding refill's plain /work got %d, want 410", m.code)
	}
	if ph := phaseOf(st, "i-0r9"); ph != mBooting || idleMachines(st) != 0 || len(parkIDs(st)) != 0 {
		t.Fatalf("after the 410 i-0r9 is %v, idle %d: it was queued or parked", ph, idleMachines(st))
	}
}

// 9. A refill first seen running that EC2 then lists stopping is timed by parkLate from that listing: it ends past it, and
// not before. Its LaunchTime is under hibReady+parkLate, so only the listing's time can end it.
func TestARefillListedStoppingIsBoundedByParkLateFromThatListing(t *testing.T) {
	now := time.Now()
	launch := now.Add(-30 * time.Second)
	listed := func(state string) *Machine { return poolListed("i-0r1", state, launch, launch.Add(time.Second)) }
	st := restartedSet(5, now, listed("running"))
	st.Seen("us-east-1", []*Machine{listed("stopping")}, now, now)
	if ph := phaseOf(st, "i-0r1"); ph != mHibernating {
		t.Fatalf("listed stopping, it is %v, want hibernating", ph)
	}
	st.Reconcile(now.Add(parkLate-5*time.Second), bounds)
	if ph := phaseOf(st, "i-0r1"); ph != mHibernating {
		t.Fatalf("5 s inside parkLate it is %v (%q), want hibernating", ph, whyOf(st, "i-0r1"))
	}
	st.Reconcile(now.Add(parkLate+5*time.Second), bounds)
	if ph := phaseOf(st, "i-0r1"); ph != mEnding || whyOf(st, "i-0r1") != "it did not hibernate in time" {
		t.Fatalf("5 s past parkLate it is %v (%q), want ending for not hibernating in time", ph, whyOf(st, "i-0r1"))
	}
}

// 10. A refill that never reaches /work (no job reattaches, no agent comes) is ended as "no connection", as any booting
// machine is, once past bootGrace and the window from the listing that adopted it.
func TestAnAdoptedRefillThatNeverReachesWorkEndsAsNoConnection(t *testing.T) {
	now := time.Now()
	st := restartedSet(5, now, refillListed("i-0r1", "running", now))
	st.Reconcile(now.Add(time.Minute), bounds) // launched 90 s before the listing: 2m30s old, inside bootGrace
	if ph := phaseOf(st, "i-0r1"); ph != mBooting {
		t.Fatalf("inside bootGrace it is %v (%q), want booting", ph, whyOf(st, "i-0r1"))
	}
	st.Reconcile(now.Add(bootGrace+bounds.window+time.Minute), bounds)
	if ph := phaseOf(st, "i-0r1"); ph != mEnding || whyOf(st, "i-0r1") != "no connection" {
		t.Fatalf("past bootGrace and the window it is %v (%q), want ending for no connection", ph, whyOf(st, "i-0r1"))
	}
}
