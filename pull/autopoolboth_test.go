package main

import (
	"slices"
	"testing"
	"time"
)

// Only a machine resumed from hibernation stalls against GitHub (the Nov 29 burst lab); a cold launch and a pool
// machine that never slept do not. So superci-4cpu and superci-8cpu ship with no hibernated reserve, and each one's
// running pool follows its demand (autopool), topped up by cold launches.

// arriveAt puts n jobs' arrivals in the set's meter at at, as the dispatcher does for each job routed to it.
func arriveAt(st *DispatchSet, n int, at time.Time) {
	st.mu.Lock()
	defer st.mu.Unlock()
	for i := 0; i < n; i++ {
		st.arrive(at)
	}
}

// shippedListener is a listener over the shipped config's dispatch sets, each listed in its regions with machines.
func shippedListener(t *testing.T, now time.Time, machines ...*Machine) (*Listener, map[string]*DispatchSet) {
	t.Helper()
	c := shippedConfig(t)
	sets := map[string]*DispatchSet{}
	l := &Listener{cfg: c, pins: map[string]int{}, profiles: map[string]Profile{}}
	for _, spec := range c.Sets() {
		if !spec.Dispatch {
			continue
		}
		d := NewDispatchSet(spec, nil, []string{"us-east-1"}, now.Add(-time.Hour))
		var listed []*Machine
		for _, m := range machines {
			if m.Set == spec.Name {
				listed = append(listed, m)
			}
		}
		d.Seen("us-east-1", listed, now, now)
		sets[spec.Label] = d
		l.dsets = append(l.dsets, d)
	}
	return l, sets
}

// Both shipped overrides turn autopool on for superci-4cpu and superci-8cpu, and the shipped one keeps no reserve, so
// nothing resumes.
func TestBothSizesFollowDemandInBothOverridesAndTheShippedOneKeepsNoReserve(t *testing.T) {
	want := []string{"superci-4cpu", "superci-8cpu"}
	for _, name := range []string{"override.json", "override.routed.json"} {
		o := readOverride(t, name)
		ap, _ := o["autopool"].(map[string]any)
		raw, _ := ap["sizes"].([]any)
		var got []string
		for _, v := range raw {
			s, _ := v.(string)
			got = append(got, s)
		}
		slices.Sort(got)
		if !slices.Equal(got, want) {
			t.Errorf("deploy/%s: autopool.sizes %v, want %v", name, got, want)
		}
	}
	_, reserve := sizesOf(t, readOverride(t, "override.json"))
	for _, name := range want {
		if h := reserve[name]["hibernated"]; h != float64(0) {
			t.Errorf("deploy/override.json: %s hibernated %v, want 0: a resumed machine stalls", name, h)
		}
	}
}

// As shipped, a burst's pool is held past the 30-minute window both sizes measure, every machine of it launches cold, and
// it steps down by a quarter once need has stayed below it for 300 s: 31 minutes on and 35 minutes on still hold the whole
// burst, and at 36 minutes the first step (10 to 8) has been taken.
func TestAShippedSetHoldsItsBurstsPoolByItsOwnRuleAndTopsItUpCold(t *testing.T) {
	t0 := time.Now().Add(-time.Hour)
	l, sets := shippedListener(t, t0)
	for _, d := range sets {
		arriveAt(d, 10, t0)
	}
	l.setPools(t0)
	for label, d := range sets {
		if snap := d.Snapshot(t0); snap.Pool != 10 {
			t.Fatalf("%s: pool %d at the burst, want its 10", label, snap.Pool)
		}
		resume, _, cold := d.Plan(t0)
		if len(resume) != 0 || cold != 10 {
			t.Fatalf("%s: resumed %d and launched %d cold, want none resumed and 10 cold: the shipped reserve is 0", label, len(resume), cold)
		}
	}
	want := map[time.Duration]map[string]int{
		31 * time.Minute: {"superci-4cpu": 10, "superci-8cpu": 10},
		35 * time.Minute: {"superci-4cpu": 10, "superci-8cpu": 10},
		36 * time.Minute: {"superci-4cpu": 8, "superci-8cpu": 8},
	}
	for at := 15 * time.Second; at <= 36*time.Minute; at += 15 * time.Second {
		l.setPools(t0.Add(at))
		for label, n := range want[at] {
			if snap := sets[label].Snapshot(t0.Add(at)); snap.Pool != n {
				t.Fatalf("%s at +%s: pool %d, want %d", label, at, snap.Pool, n)
			}
		}
	}
}
