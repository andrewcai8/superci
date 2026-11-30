package main

import (
	"net/http"
	"testing"
	"time"
)

// AWS's notice on an idle machine of the pool ends it, loses no job and re-runs nothing: the pool's deficit launches its
// replacement on the next round.
func TestASpotNoticeOnAnIdleMachineEndsItAndThePoolRefillsIt(t *testing.T) {
	store := &fakeS3{objects: map[string]string{}}
	p := startDispatcher(t, store, identityTags(), spotSet("i-0m1", "i-0m2"))
	p.st.SetPool(2)
	p.machine(t, "i-0m1")
	p.machine(t, "i-0m2")
	waitUntil(t, "both machines wait", func() bool { return phaseOf(p.st, "i-0m1") == mWaiting && phaseOf(p.st, "i-0m2") == mWaiting })
	if _, n := p.st.Deficit(time.Now()); n != 0 {
		t.Fatalf("a full pool launches %d", n)
	}
	h, _ := noticeServer(p, trusting{})
	if code := postNotice(h, "i-0m1", instanceAction(time.Now().Add(2*time.Minute))); code != http.StatusNoContent {
		t.Fatalf("notice: %d, want 204", code)
	}
	end, lost := p.st.Reconcile(time.Now(), bounds)
	if len(end) != 1 || end[0].ID != "i-0m1" || len(lost) != 0 {
		t.Fatalf("terminate %v and lose %v, want the noticed machine ended and no job lost", end, lost)
	}
	if _, n := p.st.Deficit(time.Now()); n != 1 {
		t.Fatalf("the pool's deficit after the reclaim is %d, want 1: the machine is replaced", n)
	}
}
