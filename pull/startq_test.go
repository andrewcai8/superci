package main

import (
	"context"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"
)

func startLogFleet(s *startLog, every time.Duration) *Fleet {
	return &Fleet{regions: []*Region{{Name: "us-east-1", Weight: 1, power: s}}, powerWait: 2 * time.Millisecond, startEvery: every}
}

// queueIdle says whether the region's queue holds nothing and paces no call.
func queueIdle(f *Fleet) bool {
	q := f.startQueue("us-east-1")
	q.mu.Lock()
	defer q.mu.Unlock()
	return !q.running && len(q.waiting) == 0 && len(q.splits) == 0
}

// EC2 refuses a StartInstances whole when one machine in it cannot start, naming none. A batch of two zones, one with no
// room, starts every machine of the zone with room, keeps the others asleep for their pool's capacity, and costs a call
// per pool, not a call per machine.
func TestAResumeBatchWithOneZoneOutOfCapacityStartsTheRest(t *testing.T) {
	now := time.Now()
	st, inA, inB := iceSet(now)
	st.SetPool(10)
	resume, _, _ := st.Plan(now)
	if len(resume) != 10 {
		t.Fatalf("drew %d, want all 10", len(resume))
	}
	pw := newPower(5, 2)
	for _, id := range inB {
		pw.refuse[id] = "InsufficientInstanceCapacity"
	}
	log := &startLog{power: pw}
	st.resumeAll(context.Background(), startLogFleet(log, 0), resume)
	for _, id := range inA {
		if pw.started[id] != 1 {
			t.Fatalf("%s in the zone with room started %d times, want once (calls %v)", id, pw.started[id], log.calls)
		}
	}
	for _, id := range inB {
		if m := st.machines[id]; pw.started[id] != 0 || m.phase != mHibernated || !m.back {
			t.Fatalf("%s in the zone with no room: started %d, %v (back %v), want asleep in the pool", id, pw.started[id], m.phase, m.back)
		}
	}
	if c := st.TakeCounts(); c.ResumeICE != 2 || c.ResumeFailed != 0 || c.ResumeLate != 0 {
		t.Fatalf("counts %+v, want 2 ICE and no fallback", c)
	}
	if len(log.calls) != 3 || len(log.calls[0]) != 10 {
		t.Fatalf("calls %v, want the batch of 10, then one per zone", log.calls)
	}
	if !st.iceCooled(iceKey("us-east-1", "us-east-1b", "m8azn.3xlarge"), time.Now()) || st.iceCooled(iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"), time.Now()) {
		t.Fatal("want us-east-1b's pool cooled and us-east-1a's open")
	}
}

// A resume asked of an idle queue goes at once, not after a pacing period; once the burst is spent, the resumes that
// come while one waits for its turn share its call.
func TestAResumeOnAnIdleQueueGoesAtOnceAndLaterOnesShareACall(t *testing.T) {
	pw := newPower(5, 2)
	log := &startLog{power: pw}
	f := startLogFleet(log, 0)
	asked := time.Now()
	if r := f.Start(context.Background(), "us-east-1", machinesOf([]string{"i-0first"})); len(r) != 0 {
		t.Fatalf("refused %v", r)
	}
	if d := time.Since(asked); d > startEvery/4 {
		t.Fatalf("one resume on an idle queue took %v, want it sent at once (pace %v)", d, startEvery)
	}
	for i := range startBurst - 1 {
		f.Start(context.Background(), "us-east-1", machinesOf([]string{fmt.Sprintf("i-0burst%d", i)}))
	}
	var wg sync.WaitGroup
	for i := range 20 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if r := f.Start(context.Background(), "us-east-1", machinesOf([]string{fmt.Sprintf("i-0late%02d", i)})); len(r) != 0 {
				t.Errorf("refused %v", r)
			}
		}()
	}
	wg.Wait()
	if len(log.calls) > startBurst+2 || pw.throttled != 0 {
		t.Fatalf("%d calls (%d throttled) for %d resumes: %v, want the 20 after the burst to share one or two", len(log.calls), pw.throttled, startBurst+20, log.calls)
	}
}

// The queue lives in the process. After a restart, a resume the process before had sent is listed running (EC2 sets a
// start's LaunchTime) and is a machine of the set, and one it still held queued is listed stopped and sleeps in the
// pool. The process before never starts a queued machine after its caller gave up on it: it was not sent.
func TestARestartAdoptsSentResumesRunningAndQueuedOnesAsleep(t *testing.T) {
	now := time.Now()
	ids := []string{"i-0h1", "i-0h2", "i-0h3", "i-0h4", "i-0h5"}
	st := hibDispatchSet(5, ids...)
	pw := newPower(1, 0.001) // one call's token, then every call throttled
	f := startLogFleet(&startLog{power: pw}, 5*time.Millisecond)
	st.SetPool(1)
	first, _, _ := st.Plan(now)
	st.resumeAll(context.Background(), f, first)
	st.SetPool(5)
	queued, _, _ := st.Plan(now)
	if len(first) != 1 || len(queued) != 4 || pw.started[first[0].ID] != 1 {
		t.Fatalf("drew %v then %v, started %v", first, queued, pw.started)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { st.resumeAll(ctx, f, queued); close(done) }()
	waitUntil(t, "the second call is throttled", func() bool { pw.mu.Lock(); defer pw.mu.Unlock(); return pw.throttled > 0 })

	restarted := hibDispatchSet(5)
	var listed []*Machine
	for _, id := range ids {
		l := &Machine{ID: id, Set: "superci-4cpu", Region: "us-east-1", Launched: now.Add(-10 * time.Minute), Born: now.Add(-10 * time.Minute),
			Dispatch: true, Hib: true, RootGB: 64, State: "stopped", Lifecycle: "on-demand"}
		if pw.started[id] > 0 {
			l.State, l.Launched = "running", time.Now()
		}
		listed = append(listed, l)
	}
	restarted.Seen("us-east-1", listed, time.Now(), time.Now())
	sent := restarted.machines[first[0].ID]
	if sent == nil || sent.back || sent.phase == mHibernated {
		t.Fatalf("the sent resume was adopted %+v, want a running machine of the set", sent)
	}
	for _, m := range queued {
		if a := restarted.machines[m.ID]; a == nil || !a.back || a.phase != mHibernated {
			t.Fatalf("the queued resume %s was adopted %+v, want asleep in the pool", m.ID, a)
		}
	}

	cancel()
	<-done
	waitUntil(t, "the queue empties", func() bool { return queueIdle(f) })
	for _, m := range queued {
		if pw.started[m.ID] != 0 || phaseOf(st, m.ID) != mHibernated {
			t.Fatalf("%s was started %d times after its caller gave up, or is %v, want never sent and asleep", m.ID, pw.started[m.ID], phaseOf(st, m.ID))
		}
	}
	if c := st.TakeCounts(); c.ResumeLate != 4 || c.ResumeFailed != 0 {
		t.Fatalf("counts %+v, want the 4 queued resumes late", c)
	}
}

// Many callers, throttles, a zone with no room, a machine in a wrong state and callers that give up: each machine asked
// has exactly one outcome, EC2 started it at most once, and it was started exactly when its outcome says so.
func TestEveryQueuedResumeHasOneOutcomeThatMatchesEC2(t *testing.T) {
	pw := newPower(2, 100) // slower than the queue's pace below, so calls are throttled
	f := startLogFleet(&startLog{power: pw}, 2*time.Millisecond)
	pw.refuse["i-0c00-07"] = "IncorrectInstanceState"      // named in EC2's message: taken out of its call
	pw.refuse["i-0c01-04"] = "InvalidInstanceID.Malformed" // named in no message: its call is halved down to it
	type result struct {
		ms  []*Machine
		got map[string]error
	}
	results := make([]result, 24)
	var wg sync.WaitGroup
	for c := range results {
		var ms []*Machine
		for i := range 12 {
			az := []string{"us-east-1a", "us-east-1b", "us-east-1x"}[i%3]
			id := fmt.Sprintf("i-0c%02d-%02d", c, i)
			if az == "us-east-1x" {
				pw.refuse[id] = "InsufficientInstanceCapacity"
			}
			ms = append(ms, &Machine{ID: id, Region: "us-east-1", AZ: az, Type: "m8a.large"})
		}
		results[c].ms = ms
	}
	for c := range results {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx, cancel := context.Background(), context.CancelFunc(func() {})
			if c%4 == 3 {
				ctx, cancel = context.WithTimeout(ctx, 15*time.Millisecond) // gives up early
			}
			defer cancel()
			results[c].got = f.Start(ctx, "us-east-1", results[c].ms)
		}()
	}
	wg.Wait()
	waitUntil(t, "the queue empties", func() bool { return queueIdle(f) })
	pw.mu.Lock()
	defer pw.mu.Unlock()
	if pw.throttled == 0 {
		t.Fatal("no call was throttled: the fake did not test the requeue")
	}
	gaveUp := 0
	for _, r := range results {
		for _, m := range r.ms {
			err, refused := r.got[m.ID]
			switch {
			case pw.started[m.ID] > 1:
				t.Fatalf("%s started %d times", m.ID, pw.started[m.ID])
			case refused && pw.started[m.ID] != 0:
				t.Fatalf("%s was started, and its caller told %v", m.ID, err)
			case !refused && pw.started[m.ID] != 1:
				t.Fatalf("%s was never started, and its caller told it was", m.ID)
			case refused && noAnswer(err):
				gaveUp++
			case refused && pw.refuse[m.ID] != errCode(err):
				t.Fatalf("%s refused %v, want %q or not sent", m.ID, err, pw.refuse[m.ID])
			}
		}
	}
	if gaveUp == 0 {
		t.Fatal("no caller gave up with machines queued: the test did not test withdrawal")
	}
	if !slices.ContainsFunc(results[0].ms, func(m *Machine) bool { return pw.started[m.ID] == 1 }) {
		t.Fatal("the first caller started nothing")
	}
}
