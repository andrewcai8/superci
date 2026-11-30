package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// A run's lost jobs are re-run once, in one request when they are the run's only failures, and never while the run re-runs.
// Nov 28 00:04:45Z: job 140793942797 of run 46085477154 was re-run (201), and its sibling 140793942805, lost to the same F2
// reclaims, was asked 3 s later and refused 403: a run that is re-running takes no other re-run. It was never re-run.

// ghJob is a job of a run as GitHub's jobs listing answers it.
type ghJob struct {
	ID         int64  `json:"id"`
	Name       string `json:"name"`
	RunnerName string `json:"runner_name"`
	Conclusion string `json:"conclusion"`
}

// aRun is GitHub for one run: its status, its latest attempt's jobs, and the re-runs it took. A re-run is refused 403 while
// the run is not completed, as GitHub refuses it; one it takes starts an attempt (the run is in progress again), which its
// reads may not show at once (lag).
type aRun struct {
	mu      sync.Mutex
	status  string
	jobs    []ghJob
	reruns  []string // the paths of the re-runs it took
	refused int      // the re-runs it refused
	lose    int      // the next re-runs to take and then answer 502, as an answer lost on the way
	// lag is how many reads of the run after a re-run it took still say completed (Nov 28: one 3 s later did), and stale
	// how many are left.
	lag, stale int
}

func (g *aRun) RoundTrip(req *http.Request) (*http.Response, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	body, status := "{}", http.StatusOK
	switch path := req.URL.Path; {
	case req.Method == http.MethodPost && (strings.HasSuffix(path, "/rerun") || strings.HasSuffix(path, "/rerun-failed-jobs")):
		if g.status != "completed" {
			g.refused++
			status = http.StatusForbidden
			break
		}
		g.reruns = append(g.reruns, strings.TrimPrefix(path, "/repos/o/r/actions/"))
		g.status, g.stale, status = "in_progress", g.lag, http.StatusCreated
		if g.lose > 0 {
			g.lose--
			status = http.StatusBadGateway
		}
	case strings.HasSuffix(path, "/jobs"):
		b, _ := json.Marshal(map[string][]ghJob{"jobs": g.jobs})
		body = string(b)
	default:
		body = `{"status":"` + g.status + `"}`
		if g.stale > 0 {
			g.stale--
			body = `{"status":"completed"}`
		}
	}
	return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{}}, nil
}

// complete ends the attempt a re-run started, with the run's jobs as it left them.
func (g *aRun) complete(jobs ...ghJob) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.status, g.jobs = "completed", jobs
}

func (g *aRun) took() []string {
	g.mu.Lock()
	defer g.mu.Unlock()
	return slices.Clone(g.reruns)
}

func restOf(g http.RoundTripper) *REST {
	return &REST{org: "o", http: &http.Client{Transport: g}, token: "t", expires: time.Now().Add(time.Hour)}
}

func noProofNeeded(context.Context, []string) (map[string]bool, error) { return map[string]bool{}, nil }

// lostOn is the job an identity ran on a machine a spot reclaim took, as the dispatcher reports it.
func lostOn(machine, name, runner string) JobRef {
	return JobRef{Owner: "o", Repo: "r", RunID: 5, Name: name, Runner: runner, Instance: machine, Reclaimed: true}
}

func TestTwoLostJobsOfOneRunAreReRunInOneRequest(t *testing.T) {
	gh := &aRun{status: "completed", lag: 2, jobs: []ghJob{
		{ID: 11, Name: "cpu4_1 (12, 102)", RunnerName: "superci-id-4cpu-3", Conclusion: "failure"},
		{ID: 12, Name: "cpu4_1 (23, 117)", RunnerName: "superci-id-4cpu-9", Conclusion: "failure"},
		{ID: 13, Name: "gate", RunnerName: "superci-id-4cpu-3", Conclusion: "success"},
	}}
	r := NewRerunner(restOf(gh), noProofNeeded)
	now := time.Now()
	r.Add(lostOn("i-0a", "cpu4_1 (12, 102)", "superci-id-4cpu-3"), now, true)
	r.Add(lostOn("i-0b", "cpu4_1 (23, 117)", "superci-id-4cpu-9"), now, true)
	r.pass(context.Background())
	r.pass(context.Background())
	if got := gh.took(); !slices.Equal(got, []string{"runs/5/rerun-failed-jobs"}) || gh.refused != 0 {
		t.Fatalf("re-runs taken %v, refused %d; want the run's failed jobs re-run in one request and none refused", got, gh.refused)
	}
}

// When the run also failed by itself, the lost jobs go one at a time: the first now, the next once the attempt it started
// has completed. None is asked while the run re-runs, and the job that failed by itself is not re-run.
func TestALostJobBesideOneThatFailedByItselfWaitsForTheFirstReRunsAttempt(t *testing.T) {
	gh := &aRun{status: "completed", lag: 2, jobs: []ghJob{
		{ID: 11, Name: "unit (1/3)", RunnerName: "superci-id-4cpu-3", Conclusion: "failure"},
		{ID: 12, Name: "unit (2/3)", RunnerName: "superci-id-4cpu-9", Conclusion: "failure"},
		{ID: 13, Name: "unit (3/3)", RunnerName: "superci-id-4cpu-4", Conclusion: "failure"}, // failed by itself
	}}
	r := NewRerunner(restOf(gh), noProofNeeded)
	now := time.Now()
	r.Add(lostOn("i-0a", "unit (1/3)", "superci-id-4cpu-3"), now, true)
	r.Add(lostOn("i-0b", "unit (2/3)", "superci-id-4cpu-9"), now, true)
	for range 4 { // the run re-runs, GitHub's first reads still say completed: nothing more is asked
		r.pass(context.Background())
	}
	if got := gh.took(); len(got) != 1 || gh.refused != 0 {
		t.Fatalf("re-runs taken %v, refused %d; want one job now and none asked while its attempt runs", got, gh.refused)
	}
	first, other := gh.took()[0], "jobs/12/rerun"
	done, left := ghJob{ID: 21, Name: "unit (1/3)", RunnerName: "superci-id-4cpu-5", Conclusion: "success"}, ghJob{ID: 12, Name: "unit (2/3)", RunnerName: "superci-id-4cpu-9", Conclusion: "failure"}
	switch first {
	case "jobs/11/rerun":
	case "jobs/12/rerun":
		other = "jobs/11/rerun"
		done, left = ghJob{ID: 22, Name: "unit (2/3)", RunnerName: "superci-id-4cpu-5", Conclusion: "success"}, ghJob{ID: 11, Name: "unit (1/3)", RunnerName: "superci-id-4cpu-3", Conclusion: "failure"}
	default:
		t.Fatalf("re-ran %s first, want one of the lost jobs alone", first)
	}
	gh.complete(done, left, ghJob{ID: 13, Name: "unit (3/3)", RunnerName: "superci-id-4cpu-4", Conclusion: "failure"})
	r.pass(context.Background())
	r.pass(context.Background())
	if got, want := gh.took(), []string{first, other}; !slices.Equal(got, want) || gh.refused != 0 {
		t.Fatalf("re-runs taken %v, refused %d; want %v: the second lost job once the first's attempt completed, never job 13", got, gh.refused, want)
	}
}
