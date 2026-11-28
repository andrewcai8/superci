package main

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
)

// iceSet is superci-8cpu keeping 10 hibernated, with sleepers listed asleep: 8 of m8azn.3xlarge in us-east-1a (the
// oldest) and 2 in us-east-1b.
func iceSet(now time.Time) (*DispatchSet, []string, []string) {
	st := NewDispatchSet(SetSpec{Name: "superci-8cpu", Label: "superci-8cpu", Max: 100, Dispatch: true, Hibernated: 10,
		Types: []string{"m8azn.3xlarge", "m8a.2xlarge"}}, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	var listed []*Machine
	var a, b []string
	for i := range 10 {
		az, id := "us-east-1a", fmt.Sprintf("i-0a%02d", i)
		if i >= 8 {
			az, id = "us-east-1b", fmt.Sprintf("i-0b%02d", i)
			b = append(b, id)
		} else {
			a = append(a, id)
		}
		listed = append(listed, &Machine{ID: id, Set: "superci-8cpu", Region: "us-east-1", AZ: az, Type: "m8azn.3xlarge", Launched: now.Add(-time.Duration(40-i) * time.Minute),
			Dispatch: true, Hib: true, RootGB: 128, State: "stopped", Lifecycle: "on-demand"})
	}
	st.Seen("us-east-1", listed, now, now)
	return st, a, b
}

func azOf(st *DispatchSet, ids []*Machine) []string {
	var out []string
	for _, m := range ids {
		out = append(out, st.machines[m.ID].AZ)
	}
	return out
}

// A stopped machine starts only in its own zone and on its own type, so EC2's InsufficientInstanceCapacity for a resume
// says nothing against the sleeper: it is kept asleep, the job it was drawn for is owed a cold launch, and its pool
// (region, zone, type) is cooled for iceCool, so the next resume is drawn elsewhere. Production, Nov 28 17:22-17:23Z: 14
// of 16 resumes refused this way, 14 hydrated sleepers ended and 8 of 102 hand-offs counted as fallbacks.
func TestAnICEResumeKeepsTheSleeperAndCoolsItsPool(t *testing.T) {
	now := time.Now()
	st, inA, _ := iceSet(now)
	st.SetPool(8)
	resume, _, n := st.Plan(now)
	if len(resume) != 8 || n != 0 || slices.ContainsFunc(azOf(st, resume), func(az string) bool { return az != "us-east-1a" }) {
		t.Fatalf("drew %v (zones %v) and %d cold, want the 8 oldest, all in us-east-1a", resume, azOf(st, resume), n)
	}
	pw := newPower(1000, 1000)
	for _, id := range inA {
		pw.refuse[id] = "InsufficientInstanceCapacity"
	}
	st.resumeAll(context.Background(), powerFleet(pw), resume)
	for _, id := range inA {
		if m := st.machines[id]; m.phase != mHibernated || !m.back {
			t.Fatalf("%s is %v (back %v) after an ICE on its resume, want asleep in the pool", id, m.phase, m.back)
		}
	}
	c := st.TakeCounts()
	if c.ResumeICE != 8 || c.ResumeFailed != 0 || c.ResumeLate != 0 {
		t.Fatalf("counts %+v, want 8 ICE and no failed or late resume (no fallback)", c)
	}
	resume, round, n := st.Plan(now)
	if len(resume) != 0 || n != 8 {
		t.Fatalf("after the ICE drew %v and launched %d cold, want the 8 deficits launched cold", resume, n)
	}
	var cold []*Machine
	for i := range 8 {
		cold = append(cold, &Machine{ID: fmt.Sprintf("i-0c%02d", i), Region: "us-east-1", AZ: "us-east-1c", Type: "m8azn.3xlarge", Launched: now, Dispatch: true})
	}
	st.Launched(round, cold, now)
	st.SetPool(9)
	resume, _, _ = st.Plan(now)
	if len(resume) != 1 || st.machines[resume[0].ID].AZ != "us-east-1b" {
		t.Fatalf("the next draw took %v (zones %v), want a sleeper of us-east-1b: us-east-1a's pool is cooled", resume, azOf(st, resume))
	}
	if snap := st.Snapshot(now); snap.HibBreakerOpen || len(st.parkFails) != 0 || !st.hibProven {
		t.Fatalf("ICE on resumes moved the hibernation breaker: open %v, failures %d, proven %v", snap.HibBreakerOpen, len(st.parkFails), st.hibProven)
	}
	st.SetPool(10)
	resume, _, _ = st.Plan(now.Add(iceCool + time.Second))
	if !slices.Contains(azOf(st, resume), "us-east-1a") {
		t.Fatalf("after the cooldown drew %v (zones %v), want us-east-1a used again", resume, azOf(st, resume))
	}
	m := Metrics{Dispatch: []DispatchSnapshot{st.Snapshot(now)}, DispatchCounts: map[string]DispatchCounts{"superci-8cpu": {ResumeICE: 8}}, StalledBy: map[string]bool{}}
	var ice, fallbacks float64 = -1, -1
	for _, d := range metricData(m, now) {
		switch aws.ToString(d.MetricName) {
		case "ResumeICE":
			ice = aws.ToFloat64(d.Value)
		case "ResumeFallbacks":
			fallbacks = aws.ToFloat64(d.Value)
		}
	}
	if ice != 8 || fallbacks != 0 {
		t.Fatalf("metrics ResumeICE %v ResumeFallbacks %v, want 8 and 0", ice, fallbacks)
	}
}

// EC2's answer as production logged it: the SDK's three tries, then the code. The code is read through the wrapping.
func TestCapacityShortReadsTheSDKsWrappedAnswer(t *testing.T) {
	prod := fmt.Errorf("operation error EC2: StartInstances, exceeded maximum number of attempts, 3, https response error StatusCode: 500, RequestID: x, %w", apiErr("InsufficientInstanceCapacity"))
	for _, err := range []error{prod, apiErr("InsufficientCapacity"), apiErr("Unsupported")} {
		if !capacityShort(err) {
			t.Fatalf("%v: not read as a capacity refusal", err)
		}
	}
	for _, err := range []error{apiErr("IncorrectInstanceState"), apiErr("UnauthorizedOperation"), context.DeadlineExceeded} {
		if capacityShort(err) {
			t.Fatalf("%v: read as a capacity refusal", err)
		}
	}
}

// A cooled pool clears as soon as EC2 shows it has room again: a start that succeeds there, or a machine CreateFleet
// places there.
func TestACooledPoolClearsOnceEC2PlacesAMachineThere(t *testing.T) {
	for _, how := range []string{"a start", "a launch"} {
		now := time.Now()
		st, inA, _ := iceSet(now)
		st.SetPool(1)
		resume, _, _ := st.Plan(now)
		pw := newPower(1000, 1000)
		pw.refuse[resume[0].ID] = "InsufficientInstanceCapacity"
		st.resumeAll(context.Background(), powerFleet(pw), resume)
		st.Plan(now) // the owed cold launch
		switch how {
		case "a start":
			st.machines[inA[1]].back, st.machines[inA[1]].phase = false, mResuming
			st.resumeAll(context.Background(), powerFleet(newPower(1000, 1000)), []*Machine{st.machines[inA[1]].Machine})
		case "a launch":
			round, _ := st.BackDeficit(now)
			st.LaunchedBack(round, []*Machine{{ID: "i-0new", Region: "us-east-1", AZ: "us-east-1a", Type: "m8azn.3xlarge", Launched: now, Hib: true}}, now)
		}
		st.SetPool(3)
		resume, _, _ = st.Plan(now)
		if !slices.Contains(azOf(st, resume), "us-east-1a") {
			t.Fatalf("after %s in us-east-1a drew %v (zones %v), want its pool open again", how, resume, azOf(st, resume))
		}
	}
}

// A cooled sleeper is still held to its age: one that passes its limit while its pool cools is ended, as any other.
func TestACooledSleeperStillEndsAtItsAge(t *testing.T) {
	now := time.Now()
	st, _, _ := iceSet(now)
	old := "i-0nearlimit"
	born := now.Add(-(hibLimit(old) - 2*time.Minute)) // two minutes under its limit now
	st.Seen("us-east-1", append(listedOf(st), &Machine{ID: old, Region: "us-east-1", AZ: "us-east-1a", Type: "m8azn.3xlarge", Launched: born, Born: born,
		Dispatch: true, Hib: true, RootGB: 128, State: "stopped", Lifecycle: "on-demand"}), now, now)
	st.SetPool(1)
	resume, _, _ := st.Plan(now)
	if len(resume) != 1 || resume[0].ID != old {
		t.Fatalf("drew %v, want the oldest sleeper %s", resume, old)
	}
	pw := newPower(1000, 1000)
	pw.refuse[old] = "InsufficientInstanceCapacity"
	st.resumeAll(context.Background(), powerFleet(pw), resume)
	st.SetPool(0)
	for i := 3; i < 9; i++ { // past its limit, inside its pool's cooling
		st.Plan(now.Add(time.Duration(i) * time.Minute))
	}
	if !st.iceCooled(iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"), now.Add(8*time.Minute)) || phaseOf(st, old) != mEnding {
		t.Fatalf("a sleeper past its limit while its pool cools is %v, want ended at its age", phaseOf(st, old))
	}
}

// listedOf is the set's machines as a listing would show them asleep (to list them again beside another).
func listedOf(st *DispatchSet) []*Machine {
	var out []*Machine
	for _, m := range st.machines {
		out = append(out, m.Machine)
	}
	return out
}

// Draw takes the sleepers of the size's first type before its others, whatever their ages (within a release).
func TestDrawPrefersTheSizesFirstType(t *testing.T) {
	now := time.Now()
	st := NewDispatchSet(SetSpec{Name: "superci-8cpu", Label: "superci-8cpu", Max: 100, Dispatch: true, Hibernated: 2,
		Types: []string{"m8azn.3xlarge", "m8a.2xlarge"}, HibernatedTypes: []string{"m8azn.3xlarge", "m8a.2xlarge"}}, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	st.Seen("us-east-1", []*Machine{
		{ID: "i-0older", Region: "us-east-1", AZ: "us-east-1a", Type: "m8a.2xlarge", Launched: now.Add(-time.Hour), Dispatch: true, Hib: true, State: "stopped"},
		{ID: "i-0first", Region: "us-east-1", AZ: "us-east-1a", Type: "m8azn.3xlarge", Launched: now.Add(-time.Minute), Dispatch: true, Hib: true, State: "stopped"},
	}, now, now)
	st.SetPool(1)
	if resume, _, _ := st.Plan(now); len(resume) != 1 || resume[0].ID != "i-0first" {
		t.Fatalf("drew %v, want the first type's sleeper", resume)
	}
}

// spreadFleet is superci-8cpu with hibernated_types set to both its types, in one region of three zones.
func spreadFleet(t *testing.T, z *zones) *SetFleet {
	t.Helper()
	sf := hibFleet(t, z)
	sf.spec.HibernatedTypes = []string{"m8azn.3xlarge", "m8a.2xlarge"}
	return sf
}

func plenty() map[string]int {
	left := map[string]int{}
	for _, typ := range []string{"m8azn.3xlarge", "m8a.2xlarge"} {
		for _, az := range []string{"us-east-1a", "us-east-1b", "us-east-1c"} {
			left[typ+"/subnet-"+az] = 100
		}
	}
	return left
}

// With hibernated_types set the reserve is spread over its types and the zones: one zone's ICE, or one type's, then
// costs a share of it, not all of it. Pools EC2 refuses are cooled for the next refills.
func TestWithHibernatedTypesTheReserveFillsAcrossTypesAndZones(t *testing.T) {
	z := &zones{left: plenty()}
	got, cooled := spreadFleet(t, z).LaunchBackSpread(context.Background(), "r-hib-1", 12, nil, nil)
	byType, byAZ := map[string]int{}, map[string]int{}
	for _, m := range got {
		byType[m.Type]++
		byAZ[m.AZ]++
	}
	if len(got) != 12 || byType["m8azn.3xlarge"] != 6 || byType["m8a.2xlarge"] != 6 || byAZ["us-east-1a"] != 4 || byAZ["us-east-1b"] != 4 || byAZ["us-east-1c"] != 4 || len(cooled) != 0 {
		t.Fatalf("got %d by type %v by zone %v cooled %v, want 12 spread 6/6 and 4/4/4", len(got), byType, byAZ, cooled)
	}
	// What the pool holds counts: a pool already full of sleepers gets none of the next refill.
	have := map[string]int{iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"): 4}
	got, _ = spreadFleet(t, &zones{left: plenty()}).LaunchBackSpread(context.Background(), "r-hib-2", 5, have, nil)
	for _, m := range got {
		if m.AZ == "us-east-1a" && m.Type == "m8azn.3xlarge" {
			t.Fatalf("a refill of 5 went to the pool that already holds 4: %v", got)
		}
	}
	// A zone out of capacity: the others take its share, and its pools come back cooled.
	z = &zones{left: plenty(), ice: map[string]bool{"subnet-us-east-1a": true}}
	got, cooled = spreadFleet(t, z).LaunchBackSpread(context.Background(), "r-hib-3", 12, nil, nil)
	if len(got) != 12 || slices.ContainsFunc(got, func(m *Machine) bool { return m.AZ == "us-east-1a" }) {
		t.Fatalf("with us-east-1a out of capacity got %d, %v", len(got), azList(got))
	}
	if !slices.Contains(cooled, iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge")) {
		t.Fatalf("cooled %v, want us-east-1a's pools", cooled)
	}
	// And a cooled pool is skipped by the next refill.
	got, _ = spreadFleet(t, &zones{left: plenty()}).LaunchBackSpread(context.Background(), "r-hib-4", 6, nil, map[string]bool{iceKey("us-east-1", "us-east-1b", "m8a.2xlarge"): true})
	for _, m := range got {
		if m.AZ == "us-east-1b" && m.Type == "m8a.2xlarge" {
			t.Fatal("a refill went to a cooled pool")
		}
	}
}

func azList(ms []*Machine) []string {
	var out []string
	for _, m := range ms {
		out = append(out, m.Type+"@"+m.AZ)
	}
	return out
}

// Through the set: with hibernated_types the refill spreads, and a CreateFleet ICE cools its pool in the set, so a
// resume there is not tried either. Without them the refill is LaunchBack's, the size's types in order, as before.
func TestTheRefillSpreadsOnlyWithHibernatedTypes(t *testing.T) {
	now := time.Now()
	for _, spread := range []bool{true, false} {
		z := &zones{left: plenty(), ice: map[string]bool{"subnet-us-east-1a": true}}
		sf := hibFleet(t, z)
		if spread {
			sf.spec.HibernatedTypes = []string{"m8azn.3xlarge", "m8a.2xlarge"}
		}
		st := NewDispatchSet(sf.spec, sf, []string{"us-east-1"}, now.Add(-time.Hour))
		st.Seen("us-east-1", nil, now, now)
		st.hibProven = true
		st.hibernated = 12
		st.refill(context.Background())
		types := map[string]int{}
		for _, m := range st.machines {
			types[m.Type]++
		}
		if spread && (types["m8azn.3xlarge"] != 6 || types["m8a.2xlarge"] != 6 || !st.iceCooled(iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"), now)) {
			t.Fatalf("spread refill: types %v, us-east-1a cooled %v", types, st.iceCooled(iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"), now))
		}
		if !spread && (types["m8azn.3xlarge"] != 12 || len(st.iceUntil) != 0) {
			t.Fatalf("refill without hibernated_types: types %v cooled %v, want the first type's 12 as before and nothing cooled", types, st.iceUntil)
		}
	}
}

// hibernated_types names some of the size's types, and only for a size that keeps machines hibernated; none is the
// default, which keeps the refill as it was.
func TestHibernatedTypesAreTheSizesOwn(t *testing.T) {
	ok := `{"cpu": 8, "split": 1, "max": 10, "disk_gb": 80, "types": ["m8azn.3xlarge", "m8a.2xlarge"], "dispatch": true, "hibernated": 10, "hibernated_types": ["m8azn.3xlarge", "m8a.2xlarge"]}`
	for _, tc := range []struct {
		size string
		ok   bool
	}{
		{ok, true},
		{strings.Replace(ok, `"hibernated_types": ["m8azn.3xlarge", "m8a.2xlarge"]`, `"hibernated_types": ["c5.2xlarge"]`, 1), false},
		{strings.Replace(ok, `"hibernated": 10`, `"hibernated": 0`, 1), false},
	} {
		if _, err := loadOverride(t, `{"sizes": {"superci-8cpu": `+tc.size+`}}`); (err == nil) != tc.ok {
			t.Fatalf("%s: err %v, want ok %v", tc.size, err, tc.ok)
		}
	}
	c, _ := LoadConfig("")
	for _, s := range c.Sets() {
		if len(s.HibernatedTypes) != 0 {
			t.Fatalf("%s has hibernated_types %v built in, want none", s.Name, s.HibernatedTypes)
		}
	}
	c, _ = loadOverride(t, `{"sizes": {"superci-8cpu": `+ok+`}}`)
	if i := slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == "superci-8cpu" }); !slices.Equal(c.Sets()[i].HibernatedTypes, []string{"m8azn.3xlarge", "m8a.2xlarge"}) {
		t.Fatal("the set did not get the size's hibernated_types")
	}
}

// #99's round-2 verifier: a release is decided per region and type (pins), so the proof that holds its old sleepers'
// endings must be too. A current sleeper of another type, or of the same type in another region, proves nothing for a
// stale type: 30 m8azn.xlarge sleepers on template 2 beside one current m8a.large sleeper made the hold 31, not the probe.
func TestAStaleReleaseIsHeldUntilASleeperOfItsOwnPoolProvesTheNewOne(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	for _, tc := range []struct{ name, region, typ string }{{"another type", sleepsAt, "m8a.large"}, {"another region", "us-east-2", "m8azn.xlarge"}} {
		var listed []*Machine
		for i := range 30 {
			m := asleepAged(fmt.Sprintf("i-0x%02d", i), now, time.Hour)
			m.Template = "2" // the set launches m8azn.xlarge from template 3 now
			listed = append(listed, m)
		}
		other := asleepAged("i-0cur", now, time.Minute)
		other.Region, other.Type = tc.region, tc.typ
		st := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 1000, Dispatch: true, Hibernated: 31}, nil, []string{sleepsAt, "us-east-2"}, now.Add(-time.Hour))
		st.pins = func(region, typ string) (string, string) { return "ami-new", "3" }
		st.boots = versionsOtherThanBoot("3")
		st.Seen(sleepsAt, listed, now, now)
		st.Seen("us-east-2", nil, now, now)
		if other.Region == sleepsAt {
			st.Seen(sleepsAt, append(slices.Clone(listed), other), now, now)
		} else {
			st.Seen("us-east-2", []*Machine{other}, now, now)
		}
		if room := st.staleRoom(now, sleepsAt, "m8azn.xlarge"); room != hibProbe {
			t.Fatalf("%s: the stale m8azn.xlarge sleepers may end %d now, want the probe %d: a current sleeper of %s in %s proves nothing for them", tc.name, room, hibProbe, tc.typ, tc.region)
		}
		ended := 0
		for i := range 10 {
			st.Plan(now.Add(time.Duration(i) * 61 * time.Second))
		}
		for _, m := range listed {
			if phaseOf(st, m.ID) == mEnding {
				ended++
			}
		}
		if ended > hibProbe {
			t.Fatalf("%s: %d stale m8azn.xlarge sleepers ended in 10 minutes with no m8azn.xlarge of the new release asleep in %s, want at most the probe %d", tc.name, ended, sleepsAt, hibProbe)
		}
	}
}

// With autoscale (#102) a resume is drawn only for a waiting job, and Draw clamps what is owed to that (toResume). An
// ICE on the resume leaves the job waiting, so it is still owed: the next Plan launches it cold rather than drawing
// another zone's sleeper, and once that machine boots nothing more is drawn or launched for it.
func TestWithAutoscaleAnICEResumeLeavesItsWaitingJobOwedAColdLaunch(t *testing.T) {
	now := time.Now()
	st, inA, _ := iceSet(now)
	st.SetAuto(true, 10, nil)
	st.SetPool(0)
	waitJob(st, "job-1", now)
	resume, _, n := st.Plan(now)
	if len(resume) != 1 || n != 0 || st.machines[resume[0].ID].AZ != "us-east-1a" {
		t.Fatalf("a waiting job drew %v and launched %d cold, want 1 us-east-1a sleeper resumed for it and none cold", azOf(st, resume), n)
	}
	pw := newPower(1000, 1000)
	pw.refuse[inA[0]] = "InsufficientInstanceCapacity"
	st.resumeAll(context.Background(), powerFleet(pw), resume)
	if m := st.machines[inA[0]]; m.phase != mHibernated || !m.back {
		t.Fatalf("after the ICE %s is %v, want asleep in the pool", inA[0], m.phase)
	}
	resume, round, n := st.Plan(now)
	if len(resume) != 0 || n != 1 {
		t.Fatalf("after the ICE drew %v (zones %v) and launched %d cold, want the job's cold launch and no other sleeper", resume, azOf(st, resume), n)
	}
	st.Launched(round, []*Machine{{ID: "i-0c00", Region: "us-east-1", AZ: "us-east-1c", Type: "m8azn.3xlarge", Launched: now, Dispatch: true}}, now)
	if resume, _, n := st.Plan(now.Add(time.Second)); len(resume) != 0 || n != 0 {
		t.Fatalf("with the job's machine booting drew %d and launched %d, want nothing more for it", len(resume), n)
	}
}

// The spread launches each type from that type's own hibernated template, the one ensureHib builds at the size's
// hibernated_mbps (hibVolume), never from the set's running template.
func TestTheSpreadLaunchesEachTypeFromItsOwnHibernatedTemplate(t *testing.T) {
	z := &zones{left: plenty()}
	sf := spreadFleet(t, z)
	if got, _ := sf.LaunchBackSpread(context.Background(), "r-hib-1", 12, nil, nil); len(got) != 12 {
		t.Fatalf("started %d of 12", len(got))
	}
	want := map[string]string{"m8azn.3xlarge": "lt-hib-m8azn/3", "m8a.2xlarge": "lt-hib-m8a/2"}
	for _, in := range z.calls {
		c := in.LaunchTemplateConfigs[0]
		typ := string(c.Overrides[0].InstanceType)
		if got := aws.ToString(c.LaunchTemplateSpecification.LaunchTemplateId) + "/" + aws.ToString(c.LaunchTemplateSpecification.Version); got != want[typ] {
			t.Fatalf("a %s pool launched from %s, want its hibernated template %s", typ, got, want[typ])
		}
	}
}
