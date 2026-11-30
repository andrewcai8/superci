package main

import (
	"context"
	"net/http"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/cloudwatch/types"
)

// A lost job is re-run once across listener restarts: the machine's tags bring it back to the next process (TagLost), and
// a create-only claim per run and job name (Claims.Take) holds the GitHub job that was re-run.

// tagStore is EC2's tags on the machines, as TagLost writes them and NoticedJobs reads them back after a restart.
type tagStore struct {
	mu   sync.Mutex
	tags map[string]map[string]string
}

func (s *tagStore) note(_ context.Context, j JobRef) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	m := map[string]string{"superci-pull-set": "superci-4cpu"} // every machine carries its set's tag from its launch
	for _, t := range lostTags(j) {
		m[aws.ToString(t.Key)] = aws.ToString(t.Value)
	}
	s.tags[j.Instance] = m
	return nil
}

func (s *tagStore) noticed() []JobRef {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []JobRef
	for id, tags := range s.tags {
		if j, ok := noticedTags(id, tags); ok {
			out = append(out, j)
		}
	}
	return out
}

// process is one listener process's re-runner, on the claims and the machines' tags every process shares.
func process(gh http.RoundTripper, claims *Claims, tags *tagStore) *Rerunner {
	r := NewRerunner(restOf(gh), noProofNeeded)
	r.once, r.note = claims.Take, tags.note
	r.Rebuild(tags.noticed(), time.Now())
	return r
}

// A busy machine's spot notice loses its job: the job is re-run once, by the process that learnt of it or by the next one
// after a restart, and never a second time, not even when its re-run lands on the same identity and fails again.
func TestASpotNoticeOnABusyMachineReRunsItsJobExactlyOnceAcrossRestarts(t *testing.T) {
	gh := &aRun{status: "in_progress", jobs: []ghJob{{ID: 11, Name: "unit", RunnerName: "superci-id-4cpu-17", Conclusion: "failure"}}}
	claims := &Claims{store: &fakeS3{objects: map[string]string{}}, bucket: "claims"}
	tags := &tagStore{tags: map[string]map[string]string{}}

	first := process(gh, claims, tags)
	first.Add(lostOn("i-0m1", "unit", "superci-id-4cpu-17"), time.Now(), false)
	waitUntil(t, "the machine is tagged with its lost job", func() bool { return len(tags.noticed()) == 1 })
	first.pass(context.Background()) // the run has not completed: nothing is asked
	if got := gh.took(); len(got) != 0 {
		t.Fatalf("re-ran %v before the run completed", got)
	}

	// The listener restarts before the run completes, and the next one learns of the job from the machine's tags.
	gh.complete(gh.jobs...)
	second := process(gh, claims, tags)
	second.pass(context.Background())
	second.pass(context.Background())
	if got := gh.took(); !slices.Equal(got, []string{"jobs/11/rerun"}) {
		t.Fatalf("after a restart, re-runs taken %v, want job 11 once", got)
	}

	// Its re-run lands on the same identity and fails again; another restart finds the job on the machine's tags again.
	gh.complete(ghJob{ID: 21, Name: "unit", RunnerName: "superci-id-4cpu-17", Conclusion: "failure"})
	third := process(gh, claims, tags)
	third.pass(context.Background())
	third.pass(context.Background())
	if got := gh.took(); len(got) != 1 {
		t.Fatalf("re-runs taken %v, want job 11's alone: a job is re-run once", got)
	}
	if c := third.TakeCounts(); c.Refused != 1 || c.ReRun != 0 {
		t.Fatalf("the third listener's counts %+v, want one job left as re-run once already and none re-run", c)
	}
	if c := second.TakeCounts(); c.ReRun != 1 || c.Errors != 0 {
		t.Fatalf("the second listener's counts %+v, want one job re-run", c)
	}
}

// A re-run GitHub took whose answer was lost is not sent again: the run is in progress, then its attempt holds a new job.
func TestAReRunWhoseAnswerWasLostIsNotSentAgain(t *testing.T) {
	gh := &aRun{status: "completed", lose: 1, jobs: []ghJob{{ID: 11, Name: "unit", RunnerName: "superci-id-4cpu-17", Conclusion: "failure"}}}
	claims := &Claims{store: &fakeS3{objects: map[string]string{}}, bucket: "claims"}
	tags := &tagStore{tags: map[string]map[string]string{}}
	r := process(gh, claims, tags)
	r.Add(lostOn("i-0m1", "unit", "superci-id-4cpu-17"), time.Now(), false)
	r.pass(context.Background())
	if c := r.TakeCounts(); c.Errors != 1 {
		t.Fatalf("counts %+v, want the lost answer counted as an error", c)
	}
	r.pass(context.Background())
	gh.complete(ghJob{ID: 21, Name: "unit", RunnerName: "superci-id-4cpu-17", Conclusion: "failure"})
	r.pass(context.Background())
	waitUntil(t, "the machine is tagged with its lost job", func() bool { return len(tags.noticed()) == 1 })
	process(gh, claims, tags).pass(context.Background()) // and a restart's listener after it
	if got := gh.took(); !slices.Equal(got, []string{"jobs/11/rerun"}) || gh.refused != 0 {
		t.Fatalf("re-runs taken %v, refused %d; want job 11 once", got, gh.refused)
	}
}

// A lost job's tags read back as the same job, a name past EC2's 256 characters clipped and still found in its run.
func TestALostJobsTagsReadBackAsTheSameJob(t *testing.T) {
	long := strings.Repeat("Selected backend tests on refs/heads/a-long-branch-name ", 6)
	for _, name := range []string{"unit (2/3)", long} {
		j := lostOn("i-0m1", name, "superci-id-4cpu-17")
		tags := map[string]string{"superci-pull-set": "superci-4cpu"}
		for _, t := range lostTags(j) {
			tags[aws.ToString(t.Key)] = aws.ToString(t.Value)
		}
		for k, v := range tags {
			if n := len([]rune(v)); n > tagValueMax {
				t.Fatalf("tag %s holds %d characters, over EC2's %d", k, n, tagValueMax)
			}
		}
		got, ok := noticedTags("i-0m1", tags)
		if !ok || got.Owner != "o" || got.Repo != "r" || got.RunID != 5 || got.Runner != j.Runner || got.Instance != "i-0m1" || !got.Reclaimed {
			t.Fatalf("read back %+v, want the job of %+v with its reclaim as proof", got, j)
		}
		if job, found := jobOf([]RunJob{{ID: 3, Name: "other", RunnerName: j.Runner}, {ID: 4, Name: name, RunnerName: j.Runner}}, got); !found || job.ID != 4 {
			t.Fatalf("%q read back as %q found job %+v, want job 4", clip(name, 40), clip(got.Name, 40), job)
		}
	}
	// A scale set's machine's tag reads as before: the machine's own runner.
	if got, ok := noticedTags("i-0ab", map[string]string{"superci-pull-set": "superci-16cpu", tagNoticed: "o/r/9"}); !ok || got.Runner != runnerName("superci-16cpu", "i-0ab") || got.Instance != "" {
		t.Fatalf("a scale set's notice read back as %+v", got)
	}
}

// What the re-runner did each minute is published: jobs lost, re-run, left as re-run once already, and failed requests.
func TestTheReRunnersCountsArePublished(t *testing.T) {
	got := map[string]float64{}
	for _, d := range metricData(Metrics{Reruns: RerunCounts{Lost: 4, ReRun: 3, Refused: 1, Errors: 2}}, time.Now()) {
		if len(d.Dimensions) == 0 {
			got[aws.ToString(d.MetricName)] = aws.ToFloat64(d.Value)
			if d.Unit != types.StandardUnitCount && strings.HasPrefix(aws.ToString(d.MetricName), "LostJobs") {
				t.Fatalf("%s in %s, want a count", aws.ToString(d.MetricName), d.Unit)
			}
		}
	}
	for name, want := range map[string]float64{"LostJobs": 4, "LostJobsReRun": 3, "LostJobsReRunRefused": 1, "LostJobsReRunErrors": 2} {
		if got[name] != want {
			t.Fatalf("%s = %v, want %v", name, got[name], want)
		}
	}
}
