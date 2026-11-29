package main

import (
	"context"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/ec2"
)

// startLog stands in for EC2 as power does, and records when each StartInstances call came and the machines it named.
type startLog struct {
	*power
	mu    sync.Mutex
	at    []time.Time
	calls [][]string
}

func (s *startLog) StartInstances(ctx context.Context, in *ec2.StartInstancesInput, o ...func(*ec2.Options)) (*ec2.StartInstancesOutput, error) {
	s.mu.Lock()
	s.at = append(s.at, time.Now())
	s.calls = append(s.calls, slices.Clone(in.InstanceIds))
	s.mu.Unlock()
	return s.power.StartInstances(ctx, in, o...)
}

// overRate is the first run of calls that came faster than a bucket of burst refilled at rate a second allows, or "".
func overRate(at []time.Time, burst, rate float64) string {
	for i := range at {
		for j := i; j < len(at); j++ {
			if allowed := burst + rate*at[j].Sub(at[i]).Seconds(); float64(j-i+1) > allowed+1e-9 {
				return fmt.Sprintf("calls %d to %d came in %v, over the %.1f a bucket of %v refilled %v a second allows", i, j, at[j].Sub(at[i]), allowed, burst, rate)
			}
		}
	}
	return ""
}

// Nov 28 09:06Z: us-east-1 sent 176 StartInstances in a minute, one per launcher round per set, and EC2 refused 76 for
// the request rate (a bucket of 5 refilled 2 a second, this account's). 300 sleepers drawn one a round, every 20 ms (a
// minute's burst, compressed), cost calls within that bucket: none is throttled, each drawn machine starts once or is
// refused for its pool's capacity (one zone has none), and none falls back late.
func TestABurstOfResumesStaysWithinEC2sStartRate(t *testing.T) {
	now := time.Now()
	const n = 300
	st := NewDispatchSet(SetSpec{Name: "superci-8cpu", Label: "superci-8cpu", Max: 2 * n, Dispatch: true, Hibernated: n,
		Types: []string{"m8azn.3xlarge"}}, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	pw := newPower(5, 2)
	var listed []*Machine
	for i := range n {
		az, id := "us-east-1a", fmt.Sprintf("i-0a%03d", i)
		if i%10 == 9 {
			az, id = "us-east-1c", fmt.Sprintf("i-0c%03d", i)
			pw.refuse[id] = "InsufficientInstanceCapacity"
		}
		listed = append(listed, &Machine{ID: id, Set: "superci-8cpu", Region: "us-east-1", AZ: az, Type: "m8azn.3xlarge",
			Launched: now.Add(-40*time.Minute + time.Duration(i)*time.Second), Dispatch: true, Hib: true, RootGB: 128, State: "stopped", Lifecycle: "on-demand"})
	}
	st.Seen("us-east-1", listed, now, now)
	log := &startLog{power: pw}
	f := &Fleet{regions: []*Region{{Name: "us-east-1", Weight: 1, power: log}}}
	var wg sync.WaitGroup
	var drawn []string
	for i := range n {
		st.SetPool(i + 1)
		resume, _, _ := st.Plan(time.Now())
		for _, m := range resume {
			drawn = append(drawn, m.ID)
		}
		if len(resume) > 0 {
			wg.Add(1)
			go func() { defer wg.Done(); st.resumeAll(context.Background(), f, resume) }()
		}
		time.Sleep(20 * time.Millisecond)
	}
	wg.Wait()
	if pw.throttled != 0 {
		t.Fatalf("%d of %d StartInstances calls were refused for the request rate, want none", pw.throttled, len(log.at))
	}
	if why := overRate(log.at, 5, 2); why != "" {
		t.Fatalf("%s", why)
	}
	c := st.TakeCounts()
	started := 0
	for _, id := range drawn {
		switch k := pw.started[id]; {
		case k > 1:
			t.Fatalf("%s started %d times", id, k)
		case k == 1:
			started++
		case pw.refuse[id] == "":
			t.Fatalf("%s, in a zone with room, was drawn and never started (phase %v)", id, phaseOf(st, id))
		}
	}
	if len(drawn) < n/2 || c.ResumeLate != 0 || c.ResumeFailed != 0 || c.ResumeICE != len(drawn)-started {
		t.Fatalf("drew %d, started %d, counts %+v: want every drawn machine started or refused for capacity, none late or failed", len(drawn), started, c)
	}
	t.Logf("%d drawn, %d started, %d ICE, in %d StartInstances calls", len(drawn), started, c.ResumeICE, len(log.at))
}
