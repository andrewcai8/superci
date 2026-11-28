package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
)

// drawSet is a set keeping 12 hibernated with 10 asleep in it (2 to refill).
func drawSet(now time.Time) *DispatchSet {
	var ids []string
	for i := range 10 {
		ids = append(ids, fmt.Sprintf("i-0d%02d", i))
	}
	st := hibDispatchSet(12, ids...)
	return st
}

func drawMetric(st *DispatchSet, now time.Time) float64 {
	m := Metrics{Dispatch: []DispatchSnapshot{st.Snapshot(now)}, DispatchCounts: map[string]DispatchCounts{}, StalledBy: map[string]bool{}}
	for _, d := range metricData(m, now) {
		if aws.ToString(d.MetricName) == "HibernatedDrawOff" {
			return aws.ToFloat64(d.Value)
		}
	}
	return -1
}

// The burst revert's switch: with draw off a set resumes nothing, so every deficit is a cold launch, which may take any
// zone and type, while the pool sleeps on (its ages and releases still end it) and its refill goes on. On again, Draw
// resumes as before. /state shows it (draw: false, absent while on), as does HibernatedDrawOff.
func TestWithDrawOffEveryDeficitIsAColdLaunch(t *testing.T) {
	now := time.Now()
	st := drawSet(now)
	st.SetDraw(false)
	st.SetPool(10)
	resume, _, n := st.Plan(now)
	if len(resume) != 0 || n != 10 {
		t.Fatalf("with draw off resumed %d and launched %d cold, want 0 and 10", len(resume), n)
	}
	if _, k := st.BackDeficit(now); k != 2 {
		t.Fatalf("with draw off the pool's refill asked %d, want 2: it goes on", k)
	}
	raw, _ := json.Marshal(st.Snapshot(now))
	if !strings.Contains(string(raw), `"draw":false`) || drawMetric(st, now) != 1 {
		t.Fatalf("snapshot %s metric %v, want draw false and HibernatedDrawOff 1", raw, drawMetric(st, now))
	}
	st.SetDraw(true)
	st.SetPool(15)
	if resume, _, _ := st.Plan(now); len(resume) == 0 {
		t.Fatal("with draw on again Draw resumed nothing")
	}
	raw, _ = json.Marshal(st.Snapshot(now))
	if strings.Contains(string(raw), `"draw"`) || drawMetric(st, now) != 0 {
		t.Fatalf("snapshot %s metric %v, want no draw field and HibernatedDrawOff 0 while on", raw, drawMetric(st, now))
	}
}

// With hibernated 0 the switch changes nothing: the set has no pool to draw on, and shows no draw field.
func TestTheDrawSwitchChangesNothingWithoutAPool(t *testing.T) {
	now := time.Now()
	a, b := hibDispatchSet(0), hibDispatchSet(0)
	a.SetDraw(false)
	for _, st := range []*DispatchSet{a, b} {
		st.SetPool(4)
	}
	_, _, na := a.Plan(now)
	_, nb := b.Deficit(now)
	ra, _ := json.Marshal(a.Snapshot(now))
	rb, _ := json.Marshal(b.Snapshot(now))
	if na != nb || string(ra) != string(rb) {
		t.Fatalf("draw off on a set with no pool: Plan %d vs %d, snapshot %s vs %s", na, nb, ra, rb)
	}
}

// POST /override?set=<s>&draw=off|on reaches the listener's override, logged as pool and max are; another value is
// refused.
func TestTheOverrideEndpointTakesDraw(t *testing.T) {
	var got []string
	h := Admin(func() Status { return Status{} }, func() error { return nil }, func(set string, pool, max int, draw *bool) {
		d := "-"
		if draw != nil {
			d = fmt.Sprint(*draw)
		}
		got = append(got, fmt.Sprintf("%s pool=%d max=%d draw=%s", set, pool, max, d))
	}, spare())
	buf := logs(t)
	for _, target := range []string{"/override?set=superci-8cpu&draw=off", "/override?set=superci-8cpu&draw=on", "/override?set=superci-8cpu&pool=60"} {
		if w := do(h, http.MethodPost, target); w.Code != http.StatusNoContent {
			t.Fatalf("%s: %d", target, w.Code)
		}
	}
	if w := do(h, http.MethodPost, "/override?set=superci-8cpu&draw=maybe"); w.Code != http.StatusBadRequest {
		t.Fatalf("draw=maybe answered %d, want 400", w.Code)
	}
	want := []string{"superci-8cpu pool=-1 max=-1 draw=false", "superci-8cpu pool=-1 max=-1 draw=true", "superci-8cpu pool=60 max=-1 draw=-"}
	if strings.Join(got, "|") != strings.Join(want, "|") {
		t.Fatalf("override calls %q, want %q", got, want)
	}
	if !strings.Contains(buf.String(), "draw=off") {
		t.Fatalf("the override was not logged with its draw: %s", buf.String())
	}
	// The listener applies it to the set it names.
	st := drawSet(time.Now())
	l := &Listener{pins: map[string]int{}, dsets: []*DispatchSet{st}}
	l.cfg, _ = LoadConfig("")
	off := false
	l.override("superci-4cpu", -1, -1, &off)
	st.SetPool(3)
	if resume, _, _ := st.Plan(time.Now()); len(resume) != 0 {
		t.Fatal("the listener's override with draw off left the set drawing")
	}
}

// Under autoscale the switch is ahead of toResume: a waiting job that would draw a sleeper launches cold instead.
func TestWithAutoscaleDrawOffResumesNothingForAWaitingJob(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		draw          bool
		resumes, cold int
	}{{false, 0, 1}, {true, 1, 0}} {
		st := autoSet(t, true, 4, 4, "i-0h1", "i-0h2", "i-0h3", "i-0h4")
		st.SetPool(0)
		waitJob(st, "job-1", now)
		st.SetDraw(tc.draw)
		if resume, _, n := st.Plan(now); len(resume) != tc.resumes || n != tc.cold {
			t.Fatalf("with autoscale and draw %v a waiting job drew %d and launched %d cold, want %d and %d", tc.draw, len(resume), n, tc.resumes, tc.cold)
		}
	}
}
