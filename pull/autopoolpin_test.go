package main

import (
	"testing"
	"time"
)

// pinnedListener is a listener over one followed dispatch set with sleepers, to pin and unpin through override as the
// operator's POST /override does.
func pinnedListener(t *testing.T, now time.Time, sleepers ...string) (*Listener, *DispatchSet) {
	t.Helper()
	c, err := loadOverride(t, `{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "disk_mbps": 1000, "disk_iops": 4000,
		"types": ["m8azn.xlarge"], "on_demand": true, "dispatch": true, "hibernated": 4}}, "autopool": {"sizes": ["superci-4cpu"]}}`)
	if err != nil {
		t.Fatal(err)
	}
	var d *DispatchSet
	for _, spec := range c.Sets() {
		if spec.Name == "superci-4cpu" {
			d = NewDispatchSet(spec, nil, []string{"us-east-1"}, now.Add(-time.Hour))
		}
	}
	var listed []*Machine
	for _, id := range sleepers {
		listed = append(listed, &Machine{ID: id, Set: "superci-4cpu", Region: "us-east-1", Launched: now.Add(-10 * time.Minute), Dispatch: true,
			Hib: true, RootGB: 64, State: "stopped", Lifecycle: "on-demand"})
	}
	d.Seen("us-east-1", listed, now, now)
	l := &Listener{cfg: c, pins: map[string]int{}, profiles: map[string]Profile{}, dsets: []*DispatchSet{d}}
	return l, d
}

// resumable is how many sleepers Draw may resume now (toResume), read without drawing.
func resumable(st *DispatchSet, now time.Time) int {
	st.mu.Lock()
	defer st.mu.Unlock()
	return st.toResume(now)
}

// A pin is the emergency revert to main's pool, so a pinned followed set draws as main does: with no job waiting its
// whole shortfall resumes sleepers, and none launches cold. The rule keeps measuring under the pin, and unpinning
// returns the set to the rule's draw, where only a job that would wait resumes a sleeper.
func TestAPinnedFollowedSetDrawsAsMainDoesAndAnUnpinnedOneAsTheRule(t *testing.T) {
	now := time.Now()
	sleepers := []string{"i-0h1", "i-0h2", "i-0h3", "i-0h4"}
	l, d := pinnedListener(t, now, sleepers...)
	arriveAt(d, 2, now.Add(-10*time.Second))
	l.setPools(now)
	if snap := d.Snapshot(now); snap.Pool != 2 || !snap.Follow {
		t.Fatalf("unpinned: pool %d follow %v, want need's 2, followed", snap.Pool, snap.Follow)
	}
	if n := resumable(d, now); n != 0 {
		t.Fatalf("unpinned, no job waiting: %d resumable, want 0: the pool's top-ups launch cold", n)
	}
	l.override("superci-4cpu", 3, -1, nil)
	if snap := d.Snapshot(now); snap.Pool != 3 || !snap.Follow {
		t.Fatalf("pinned to 3: pool %d follow %v, want the pin, and still followed so the rule keeps measuring", snap.Pool, snap.Follow)
	}
	if n := resumable(d, now); n != 3 {
		t.Fatalf("pinned to 3, no job waiting: %d resumable, want the whole shortfall of 3, as main draws", n)
	}
	l.override("superci-4cpu", -1, -1, nil)
	if snap := d.Snapshot(now); snap.Pool != 2 {
		t.Fatalf("pin dropped: pool %d, want need's 2", snap.Pool)
	}
	if n := resumable(d, now); n != 0 {
		t.Fatalf("pin dropped, no job waiting: %d resumable, want 0 again: the rule's draw", n)
	}
	waitJob(d, "job-1", now)
	if n := resumable(d, now); n != 1 {
		t.Fatalf("pin dropped, one job waiting: %d resumable, want 1 for the job", n)
	}
}

// The same through Plan: a pinned followed set resumes sleepers for the whole pool and launches nothing cold.
func TestAPinnedFollowedSetPlanResumesSleepersForItsWholeShortfall(t *testing.T) {
	now := time.Now()
	l, d := pinnedListener(t, now, "i-0h1", "i-0h2", "i-0h3", "i-0h4")
	l.override("superci-4cpu", 3, -1, nil)
	resume, _, cold := d.Plan(now)
	if len(resume) != 3 || cold != 0 {
		t.Fatalf("pinned to 3 with 4 asleep: resumed %d and launched %d cold, want 3 resumed and none cold", len(resume), cold)
	}
}
