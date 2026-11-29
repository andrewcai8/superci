package main

import (
	"context"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// counter reads a DispatchCounts field by name, so a test of a counter that does not exist yet fails at its assertion.
func counter(t *testing.T, c DispatchCounts, name string) int {
	t.Helper()
	f := reflect.ValueOf(c).FieldByName(name)
	if !f.IsValid() {
		t.Fatalf("DispatchCounts has no %s", name)
	}
	return int(f.Int())
}

// quotaFleet is a CreateFleet the account's vCPU quota refuses whatever the pool: an answered fleet with the code.
type quotaFleet struct {
	mu    sync.Mutex
	calls int
	code  string
}

func (q *quotaFleet) CreateFleet(context.Context, *ec2.CreateFleetInput, ...func(*ec2.Options)) (*ec2.CreateFleetOutput, error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.calls++
	return &ec2.CreateFleetOutput{Errors: []ec2types.CreateFleetError{{ErrorCode: aws.String(q.code)}}}, nil
}

// EC2 refuses a resume for the account's on-demand vCPU quota (VcpuLimitExceeded) with nothing wrong with the sleeper, as it
// does for capacity, so it must never end one: the sleepers stay asleep, the job each was drawn for is owed a cold launch,
// and the quota is the region's and the instance family's, not a zone's, so every zone of the region cools for that
// family (a draw into the sleepers of another zone would be refused the same). It counts as ResumeQuota, apart from
// ResumeICE and from the fallbacks.
func TestAQuotaRefusedResumeKeepsTheSleeperAndCoolsTheRegionsFamily(t *testing.T) {
	now := time.Now()
	st, inA, inB := iceSet(now)
	for _, id := range inB { // another type of the same family bucket, in another zone: the same quota
		st.machines[id].Type = "m8a.2xlarge"
	}
	st.SetPool(8)
	resume, _, n := st.Plan(now)
	if len(resume) != 8 || n != 0 {
		t.Fatalf("drew %d and %d cold, want the 8 oldest", len(resume), n)
	}
	pw := newPower(1000, 1000)
	for _, id := range inA {
		pw.refuse[id] = "VcpuLimitExceeded"
	}
	st.resumeAll(context.Background(), powerFleet(pw), resume)
	for _, id := range inA {
		if m := st.machines[id]; m == nil || m.phase != mHibernated || !m.back {
			t.Fatalf("%s survives as %+v after a quota refusal on its resume, want asleep in the pool", id, m)
		}
	}
	if asleep := st.Snapshot(now).Asleep; asleep != 10 {
		t.Fatalf("%d asleep after the quota refusal, want all 10 still counted", asleep)
	}
	c := st.TakeCounts()
	if c.ResumeFailed != 0 || c.ResumeLate != 0 || c.ResumeICE != 0 || counter(t, c, "ResumeQuota") != 8 {
		t.Fatalf("counts %+v, want 8 ResumeQuota and no failed, late or ICE resume", c)
	}
	resume, _, n = st.Plan(now)
	if len(resume) != 0 || n != 8 {
		t.Fatalf("after the refusal drew %d and launched %d cold, want the 8 jobs owed a cold launch and no draw from the quota's region", len(resume), n)
	}
	if snap := st.Snapshot(now); snap.HibBreakerOpen || len(st.parkFails) != 0 || !st.hibProven {
		t.Fatalf("a quota refusal moved the hibernation breaker: open %v, failures %d, proven %v", snap.HibBreakerOpen, len(st.parkFails), st.hibProven)
	}
}

// The quota is the instance family's bucket: a refusal for the standard (M) family cools the region's M sleepers in every
// zone and type, and leaves a sleeper of another bucket (G) drawable, and a refusal in one region leaves the other's.
func TestAQuotaCoolingIsTheRegionsFamilyBucketOnly(t *testing.T) {
	now := time.Now()
	st, inA, inB := iceSet(now)
	st.spec.Types = append(st.spec.Types, "g5.2xlarge", "g5.xlarge") // a set that launches a type of another bucket too
	for _, id := range inB {
		st.machines[id].Type = "g5.2xlarge" // not the standard bucket
	}
	st.SetPool(10)
	if resume := st.Draw(now); len(resume) != 10 {
		t.Fatalf("drew %d, want all 10", len(resume))
	}
	st.ResumeRefused(map[string]error{inA[0]: apiErr("VcpuLimitExceeded")})
	if m := st.machines[inA[0]]; m == nil || m.phase != mHibernated || !m.back {
		t.Fatalf("%s survives as %+v, want asleep", inA[0], m)
	}
	if drew := st.Draw(now); len(drew) != 0 {
		t.Fatalf("drew %d right after a quota refusal for the M bucket: want none of its zones' sleepers, and the G ones are all resuming already", len(drew))
	}
	// A sleeper of another bucket is not cooled, and one of the same bucket in a zone nobody asked is.
	other := &dmachine{Machine: &Machine{ID: "i-0g01", Set: "superci-8cpu", Region: "us-east-1", AZ: "us-east-1d", Type: "g5.xlarge", Hib: true, Launched: now}, back: true, phase: mHibernated, since: now}
	same := &dmachine{Machine: &Machine{ID: "i-0m01", Set: "superci-8cpu", Region: "us-east-1", AZ: "us-east-1d", Type: "m8azn.xlarge", Hib: true, Launched: now}, back: true, phase: mHibernated, since: now}
	st.mu.Lock()
	_, otherOK := st.drawable(other, now)
	_, sameOK := st.drawable(same, now)
	st.mu.Unlock()
	if !otherOK || sameOK {
		t.Fatalf("drawable: G sleeper %v (want true), M sleeper of an unasked zone %v (want false)", otherOK, sameOK)
	}
}

// A CreateFleet refused for the quota is not a pool's shortage: the region's pools of the family are all short, so the
// rest of the refill leaves them, the refill returns the quota's cooling, and the next refill asks EC2 for none of them.
func TestAQuotaShortCreateFleetCoolsTheRegionNotAPool(t *testing.T) {
	now := time.Now()
	q := &quotaFleet{code: "VcpuLimitExceeded"}
	sf := spreadFleet(t, &zones{left: plenty()})
	sf.fleet.regions[0].fleets = q
	got, cooled := sf.LaunchBackSpread(context.Background(), "r-quota-1", 12, nil, nil)
	if len(got) != 0 {
		t.Fatalf("got %d machines from a fleet the quota refuses", len(got))
	}
	first := q.calls
	st := NewDispatchSet(SetSpec{Name: "superci-8cpu", Label: "superci-8cpu", Max: 100, Dispatch: true, Hibernated: 10,
		Types: []string{"m8azn.3xlarge", "m8a.2xlarge"}}, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	st.mu.Lock()
	for _, k := range cooled {
		st.coolPool(k, now)
	}
	st.mu.Unlock()
	_, cooledNow := st.backMix(now)
	got, _ = sf.LaunchBackSpread(context.Background(), "r-quota-2", 12, nil, cooledNow)
	if len(got) != 0 || q.calls != first {
		t.Fatalf("the next refill made %d more CreateFleet calls (got %d machines), want none while the region's quota is cooling; cooled %v", q.calls-first, len(got), cooled)
	}
	// Past the cooling it asks again.
	st.mu.Lock()
	later := now.Add(iceCool + time.Second)
	st.mu.Unlock()
	_, cooledLater := st.backMix(later)
	sf.LaunchBackSpread(context.Background(), "r-quota-3", 12, nil, cooledLater)
	if q.calls == first {
		t.Fatalf("after the cooling the refill still asked for none")
	}
}

// A refusal that is not capacity or quota still ends the sleeper, as before.
func TestAResumeRefusedForAnotherReasonStillEndsTheSleeper(t *testing.T) {
	now := time.Now()
	st, inA, _ := iceSet(now)
	st.SetPool(8)
	resume := st.Draw(now)
	if len(resume) != 8 {
		t.Fatalf("drew %d, want 8", len(resume))
	}
	st.ResumeRefused(map[string]error{inA[0]: apiErr("IncorrectInstanceState"), inA[1]: apiErr("UnauthorizedOperation")})
	for _, id := range inA[:2] {
		if m := st.machines[id]; m != nil && m.phase != mEnding {
			t.Fatalf("%s is %v after a refusal that is not capacity or quota, want it ended", id, m.phase)
		}
	}
	c := st.TakeCounts()
	if c.ResumeFailed != 2 || c.ResumeICE != 0 {
		t.Fatalf("counts %+v, want 2 failed resumes and no ICE", c)
	}
	if st.machines[inA[2]].phase != mResuming {
		t.Fatalf("a sleeper nobody refused is %v, want resuming", st.machines[inA[2]].phase)
	}
	if cooling := st.coolPoolsLen(); cooling != 0 {
		t.Fatalf("%d pools cooled by a refusal that is not capacity or quota", cooling)
	}
}

// coolPoolsLen is how many pools or quotas are cooling.
func (st *DispatchSet) coolPoolsLen() int {
	st.mu.Lock()
	defer st.mu.Unlock()
	return len(st.iceUntil)
}

// ResumeQuota is published beside ResumeICE, and is no fallback; an on-demand machine placed in the region ends the
// quota's cooling, a spot one does not.
func TestResumeQuotaIsPublishedAndAPlacementEndsItsCooling(t *testing.T) {
	now := time.Now()
	st, inA, _ := iceSet(now)
	st.SetPool(8)
	st.Plan(now)
	st.ResumeRefused(map[string]error{inA[0]: apiErr("VcpuLimitExceeded")})
	m := Metrics{Dispatch: []DispatchSnapshot{st.Snapshot(now)}, DispatchCounts: map[string]DispatchCounts{"superci-8cpu": {ResumeFailed: 0}}, StalledBy: map[string]bool{}}
	m.DispatchCounts["superci-8cpu"] = st.TakeCounts()
	quota, fallbacks := -1.0, -1.0
	for _, d := range metricData(m, now) {
		switch aws.ToString(d.MetricName) {
		case "ResumeQuota":
			quota = aws.ToFloat64(d.Value)
		case "ResumeFallbacks":
			fallbacks = aws.ToFloat64(d.Value)
		}
	}
	if quota != 1 || fallbacks != 0 {
		t.Fatalf("metrics ResumeQuota %v ResumeFallbacks %v, want 1 and 0", quota, fallbacks)
	}
	spot := &Machine{ID: "i-0s01", Region: "us-east-1", AZ: "us-east-1c", Type: "m8azn.3xlarge", Lifecycle: "spot", Launched: now, Dispatch: true}
	st.Launched("r-spot", []*Machine{spot}, now)
	st.mu.Lock()
	cooled := st.iceCooled(iceKey("us-east-1", "us-east-1b", "m8azn.3xlarge"), now)
	st.mu.Unlock()
	if !cooled {
		t.Fatal("a spot machine placed ended the on-demand quota's cooling")
	}
	od := &Machine{ID: "i-0o01", Region: "us-east-1", AZ: "us-east-1c", Type: "m8a.2xlarge", Lifecycle: "on-demand", Launched: now, Dispatch: true}
	st.Launched("r-od", []*Machine{od}, now)
	st.mu.Lock()
	cooled = st.iceCooled(iceKey("us-east-1", "us-east-1b", "m8azn.3xlarge"), now)
	st.mu.Unlock()
	if cooled {
		t.Fatal("an on-demand machine placed in the region left the quota cooling")
	}
}
