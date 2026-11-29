package main

import (
	"encoding/json"
	"fmt"
	"reflect"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
)

// Nov 29, before unit-tests@50's re-route: the gate on superci-4cpu's reserve is how many m8azn.xlarge sleepers a wave can
// draw, but /state's asleep and HibernatedMachines count every machine asleep. Two kinds of them Draw skips: one past its
// age that waits for the ending cap, and one of a (region, zone, type) pool cooling for capacity, 10 minutes after EC2
// refused it (with one type over 8 zones, a cooled pool is about an eighth of the reserve). /state's drawable and
// drawable_types, and DrawableMachines (by set, and by set and type), count what Draw takes, from Draw's own rule.
func TestTheSnapshotCountsTheSleepersDrawWouldTakeByType(t *testing.T) {
	now := time.Now()
	types := []string{"m8azn.xlarge", "m8a.xlarge", "r8a.xlarge"}
	st := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 100, Dispatch: true, Hibernated: 12, Types: types},
		nil, []string{"us-east-1"}, now.Add(-time.Hour))
	var listed []*Machine
	add := func(n int, typ, az string, born time.Time) {
		for range n {
			listed = append(listed, &Machine{ID: fmt.Sprintf("i-0dr%02d", len(listed)), Set: "superci-4cpu", Region: "us-east-1", AZ: az, Type: typ,
				Launched: now.Add(-10 * time.Minute), Born: born, Dispatch: true, Hib: true, RootGB: 64, State: "stopped", Lifecycle: "on-demand"})
		}
	}
	add(5, "m8azn.xlarge", "us-east-1a", now.Add(-10*time.Minute))
	add(1, "m8azn.xlarge", "us-east-1a", now.Add(-9*time.Hour)) // past any limit under max_age_hours 8
	add(4, "m8azn.xlarge", "us-east-1b", now.Add(-10*time.Minute))
	add(2, "m8a.xlarge", "us-east-1a", now.Add(-10*time.Minute))
	st.Seen("us-east-1", listed, now, now)
	st.mu.Lock()
	st.coolPool(iceKey("us-east-1", "us-east-1b", "m8azn.xlarge"), now)
	st.mu.Unlock()

	var snap struct {
		Asleep        int            `json:"asleep"`
		Expiring      int            `json:"expiring"`
		Drawable      int            `json:"drawable"`
		DrawableTypes map[string]int `json:"drawable_types"`
	}
	raw, _ := json.Marshal(st.Snapshot(now))
	if err := json.Unmarshal(raw, &snap); err != nil {
		t.Fatal(err)
	}
	want := map[string]int{"m8azn.xlarge": 5, "m8a.xlarge": 2, "r8a.xlarge": 0}
	if snap.Asleep != 12 || snap.Expiring != 1 || snap.Drawable != 7 || !reflect.DeepEqual(snap.DrawableTypes, want) {
		t.Fatalf("snapshot %s: want asleep 12, expiring 1, drawable 7 (12 less 1 past its age and 4 of the cooling pool), drawable_types %v", raw, want)
	}

	metric := map[string]float64{}
	m := Metrics{Dispatch: []DispatchSnapshot{st.Snapshot(now)}, DispatchCounts: map[string]DispatchCounts{}, StalledBy: map[string]bool{}}
	for _, d := range metricData(m, now) {
		if aws.ToString(d.MetricName) != "DrawableMachines" {
			continue
		}
		typ := "set"
		for _, dim := range d.Dimensions {
			if aws.ToString(dim.Name) == "Type" {
				typ = aws.ToString(dim.Value)
			}
		}
		metric[typ] = aws.ToFloat64(d.Value)
	}
	if wantM := map[string]float64{"set": 7, "m8azn.xlarge": 5, "m8a.xlarge": 2, "r8a.xlarge": 0}; !reflect.DeepEqual(metric, wantM) {
		t.Fatalf("DrawableMachines %v, want %v (r8a.xlarge at 0, not missing)", metric, wantM)
	}

	// What /state calls drawable is what Draw takes, with a deficit larger than the pool.
	st.SetPool(20)
	got := map[string]int{"m8azn.xlarge": 0, "m8a.xlarge": 0, "r8a.xlarge": 0}
	for _, r := range st.Draw(now) {
		if r.AZ == "us-east-1b" || r.Born.Before(now.Add(-time.Hour)) {
			t.Errorf("Draw took %s in %s born %s: from the cooling pool or past its age", r.ID, r.AZ, r.Born.Format(time.RFC3339))
		}
		got[r.Type]++
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("Draw took %v, want what the snapshot called drawable, %v", got, want)
	}
}

// Review round 1 of #109: Draw takes none while a set is past the spend's hard stop or before every region is listed, and
// a stopped set's sleepers are all fresh to sleptTooLong (it keeps no pool), so without its own check the snapshot called
// every one of them drawable. A gate reading drawable_types would then pass for a set that can draw none.
func TestASetThatCannotDrawHasNoDrawableSleepers(t *testing.T) {
	now := time.Now()
	sleepers := func(region string) []*Machine {
		var out []*Machine
		for i := range 4 {
			out = append(out, &Machine{ID: fmt.Sprintf("i-0%s%02d", region[len(region)-1:], i), Set: "superci-4cpu", Region: region, AZ: region + "a",
				Type: "m8azn.xlarge", Launched: now.Add(-10 * time.Minute), Born: now.Add(-10 * time.Minute), Dispatch: true, Hib: true, RootGB: 64,
				State: "stopped", Lifecycle: "on-demand"})
		}
		return out
	}
	spec := SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 100, Dispatch: true, Hibernated: 12, Types: []string{"m8azn.xlarge", "m8a.xlarge"}}
	stopped := NewDispatchSet(spec, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	stopped.Seen("us-east-1", sleepers("us-east-1"), now, now)
	stopped.SetStopped(true)
	unlisted := NewDispatchSet(spec, nil, []string{"us-east-1", "us-east-2"}, now.Add(-time.Hour))
	unlisted.Seen("us-east-1", sleepers("us-east-1"), now, now) // us-east-2 not listed yet: not ready
	for name, st := range map[string]*DispatchSet{"past the hard stop": stopped, "not listed in every region": unlisted} {
		var snap struct {
			Asleep        int            `json:"asleep"`
			Drawable      int            `json:"drawable"`
			DrawableTypes map[string]int `json:"drawable_types"`
		}
		raw, _ := json.Marshal(st.Snapshot(now))
		if err := json.Unmarshal(raw, &snap); err != nil {
			t.Fatal(err)
		}
		if want := map[string]int{"m8azn.xlarge": 0, "m8a.xlarge": 0}; snap.Asleep != 4 || snap.Drawable != 0 || !reflect.DeepEqual(snap.DrawableTypes, want) {
			t.Errorf("%s: snapshot %s, want 4 asleep, none drawable, drawable_types %v", name, raw, want)
		}
		st.SetPool(10)
		if got := st.Draw(now); len(got) != 0 {
			t.Errorf("%s: Draw took %d", name, len(got))
		}
	}
}
