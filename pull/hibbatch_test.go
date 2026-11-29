package main

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/ec2"
)

// stopLog stands in for EC2 as power does, and records each StopInstances call's machines. With anon set, a not-ready
// refusal names no machine.
type stopLog struct {
	*power
	mu    sync.Mutex
	calls [][]string
	anon  bool
}

func (s *stopLog) StopInstances(ctx context.Context, in *ec2.StopInstancesInput, o ...func(*ec2.Options)) (*ec2.StopInstancesOutput, error) {
	s.mu.Lock()
	s.calls = append(s.calls, slices.Clone(in.InstanceIds))
	s.mu.Unlock()
	out, err := s.power.StopInstances(ctx, in, o...)
	if s.anon && notReady(err) {
		return nil, anonNotReady{}.err()
	}
	return out, err
}

// asked is how many StopInstances calls named id.
func (s *stopLog) asked(id string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for _, c := range s.calls {
		if slices.Contains(c, id) {
			n++
		}
	}
	return n
}

func stopLogFleet(s *stopLog) *Fleet {
	return &Fleet{regions: []*Region{{Name: "us-east-1", Weight: 1, power: s}}, powerWait: 2 * time.Millisecond}
}

// refills puts machines of the hibernated pool, launched at the given ages before now, at /work with no job waiting: each
// is to hibernate.
func refills(t *testing.T, st *DispatchSet, now time.Time, ages map[string]time.Duration) {
	t.Helper()
	var got []*Machine
	for id, age := range ages {
		got = append(got, &Machine{ID: id, Region: "us-east-1", Launched: now.Add(-age), Hib: true})
	}
	st.LaunchedBack("r", got, now)
	for id, age := range ages {
		st.machines[id].Launched = now.Add(-age)
		st.waiting(st.machine(id), labTimeWire(t), now)
		if phaseOf(st, id) != mHibernating {
			t.Fatalf("%s is %v at /work with no job waiting, want it to hibernate", id, phaseOf(st, id))
		}
	}
}

// Nov 28 23:13Z: us-east-1 was asked to hibernate 17, then up to 67 refills in one call every ~4 s, and EC2 refused each
// whole call while one machine in it was not ready, so none slept until the youngest was. A burst's ready refills are
// hibernated in the tick they are due; a young one blocks none of them, and one inside the first-launch window is not
// asked at all.
func TestABurstsReadyRefillsHibernateInTheSameTickAsOneYoungOne(t *testing.T) {
	now := time.Now()
	st := hibDispatchSet(30)
	ages := map[string]time.Duration{"i-0young": 95 * time.Second, "i-0fresh": 50 * time.Second}
	var ready []string
	for i := range 10 {
		id := fmt.Sprintf("i-0r%02d", i)
		ready = append(ready, id)
		ages[id] = time.Duration(100+5*i) * time.Second
	}
	refills(t, st, now, ages)
	pw := newPower(1000, 1000)
	pw.notReadyIDs = map[string]bool{"i-0young": true, "i-0fresh": true} // EC2's window: past 95 s for this one
	log := &stopLog{power: pw}
	st.parkAll(context.Background(), stopLogFleet(log), now)
	for _, id := range ready {
		if pw.stopped[id] != 1 {
			t.Fatalf("ready %s was hibernated %d times in the tick (calls %v), want once: a young refill blocked it", id, pw.stopped[id], log.calls)
		}
	}
	if pw.stopped["i-0young"] != 0 || phaseOf(st, "i-0young") != mHibernating {
		t.Fatalf("i-0young, which EC2 calls not ready, was hibernated or dropped (phase %v)", phaseOf(st, "i-0young"))
	}
	if n := log.asked("i-0fresh"); n != 0 {
		t.Fatalf("i-0fresh, 50 s after its launch, was in %d hibernate calls (%v), want none until its window is past", n, log.calls)
	}
}

// The reserve refills as each refill becomes ready, not all at once when the youngest is. 24 refills are launched 3 s
// apart, ask /work 45 s after their launch, and EC2 refuses each until 98 s after it (the fitted 8cpu ready point, Nov 28).
func TestTheReserveRefillsAsEachRefillBecomesReady(t *testing.T) {
	t0 := time.Now()
	st := hibDispatchSet(30)
	pw := newPower(1000, 1000)
	f := stopLogFleet(&stopLog{power: pw})
	const n, apart, boot, readyAt = 24, 3 * time.Second, 45 * time.Second, 98 * time.Second
	launched := map[string]time.Time{}
	var got []*Machine
	for i := range n {
		id := fmt.Sprintf("i-0b%02d", i)
		launched[id] = t0.Add(time.Duration(i) * apart)
		got = append(got, &Machine{ID: id, Region: "us-east-1", Launched: launched[id], Hib: true})
	}
	st.LaunchedBack("r", got, t0)
	for id, at := range launched {
		st.machines[id].Launched = at
	}
	youngestReady := t0.Add(time.Duration(n-1)*apart + readyAt)
	var levels []int
	takenBeforeYoungest := 0
	for now := t0; now.Before(t0.Add(5 * time.Minute)); now = now.Add(4 * time.Second) {
		pw.mu.Lock()
		pw.notReadyIDs = map[string]bool{}
		for id, at := range launched {
			if now.Sub(at) < readyAt {
				pw.notReadyIDs[id] = true
			}
		}
		pw.mu.Unlock()
		for id, at := range launched {
			if m := st.machine(id); !now.Before(at.Add(boot)) && phaseOf(st, id) == mBooting {
				st.waiting(m, labTimeWire(t), now)
			}
		}
		st.parkAll(context.Background(), f, now)
		taken := len(pw.stopped)
		if len(levels) == 0 || levels[len(levels)-1] != taken {
			levels = append(levels, taken)
		}
		if now.Before(youngestReady) {
			takenBeforeYoungest = taken
		}
	}
	t.Logf("hibernated counts by tick %v, %d of %d before the youngest was ready", levels, takenBeforeYoungest, n)
	if len(pw.stopped) != n {
		t.Fatalf("%d of %d refills hibernated in 5 minutes", len(pw.stopped), n)
	}
	if takenBeforeYoungest < n/2 {
		t.Fatalf("%d of %d refills hibernated before the youngest was ready (levels %v), want most: each sleeps on its own clock", takenBeforeYoungest, n, levels)
	}
	if len(levels) < 6 {
		t.Fatalf("hibernated counts went %v: want the reserve to rise step by step, not all at once", levels)
	}
}

// A whole-batch not-ready refusal is split in the tick: the machine EC2 names waits out its backoff, and the ready machines
// are asked again at once. One that names no machine is split by age, so the ready machines are taken within the backoffs
// of the not-ready one's half, never only once it is ready.
func TestAWholeBatchNotReadyRefusalIsSplitAndTheReadyAreAskedAgainAtOnce(t *testing.T) {
	now := time.Now()
	ages := map[string]time.Duration{"i-0a": 140 * time.Second, "i-0b": 130 * time.Second, "i-0c": 120 * time.Second,
		"i-0d": 110 * time.Second, "i-0e": 100 * time.Second, "i-0y": 95 * time.Second}
	ready := []string{"i-0a", "i-0b", "i-0c", "i-0d", "i-0e"}
	t.Run("named", func(t *testing.T) {
		st := hibDispatchSet(30)
		refills(t, st, now, ages)
		pw := newPower(1000, 1000)
		pw.notReadyIDs = map[string]bool{"i-0y": true}
		log := &stopLog{power: pw}
		f := stopLogFleet(log)
		st.parkAll(context.Background(), f, now)
		for _, id := range ready {
			if pw.stopped[id] != 1 {
				t.Fatalf("ready %s hibernated %d times after a batch refused for i-0y (calls %v), want once in the same tick", id, pw.stopped[id], log.calls)
			}
		}
		if pw.stopped["i-0y"] != 0 || phaseOf(st, "i-0y") != mHibernating {
			t.Fatal("i-0y, which EC2 named, was hibernated or ended")
		}
		calls := len(log.calls)
		st.parkAll(context.Background(), f, now.Add(5*time.Second))
		if len(log.calls) != calls {
			t.Fatalf("asked again 5 s later (%v): the machine EC2 named waits out its backoff", log.calls[calls:])
		}
		if c := st.TakeCounts(); c.Parked != len(ready) || c.ParkFailed != 0 {
			t.Fatalf("counts %+v, want %d hibernations and no failure", c, len(ready))
		}
	})
	t.Run("anonymous", func(t *testing.T) {
		st := hibDispatchSet(30)
		refills(t, st, now, ages)
		pw := newPower(1000, 1000)
		pw.notReadyIDs = map[string]bool{"i-0y": true}
		log := &stopLog{power: pw, anon: true}
		f := stopLogFleet(log)
		for at := now; at.Before(now.Add(50 * time.Second)); at = at.Add(4 * time.Second) {
			st.parkAll(context.Background(), f, at)
		}
		var missing []string
		for _, id := range ready {
			if pw.stopped[id] != 1 {
				missing = append(missing, id)
			}
		}
		if len(missing) > 0 {
			t.Fatalf("%s not hibernated within 50 s of a refusal naming no machine, while i-0y stays not ready (calls %v)", strings.Join(missing, ", "), log.calls)
		}
		if pw.stopped["i-0y"] != 0 || phaseOf(st, "i-0y") != mHibernating {
			t.Fatal("i-0y, not ready, was hibernated or ended")
		}
		if c := st.TakeCounts(); c.ParkFailed != 0 {
			t.Fatalf("counts %+v: a not-ready refusal naming no machine ended one", c)
		}
	})
}
