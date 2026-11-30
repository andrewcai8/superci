package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Rerunner runs again, once, each job a spot reclaim took: a job on a machine AWS gave notice it takes back, or on a
// machine EC2 says a spot interruption terminated (a dispatched job the dispatcher lost to either says so itself,
// JobRef.Reclaimed), and each identity's job the dispatcher stranded before any machine got it (JobRef.Unrun). It re-runs a job only on that proof, and only if GitHub concluded
// the job failed, so a job that failed by itself, or that a person cancelled, is left as it ended. GitHub re-runs a
// job only once its whole run has completed, and a run that is re-running takes no other re-run (403), so a lost job
// waits here until then, and a run's lost jobs go in one request. A start rebuilds the list from the machines EC2 lists
// with a notice tag (for about an hour after a reclaim): a scale set's machine is tagged by its notice, a dispatch
// machine by its lost job (note).
type Rerunner struct {
	mu    sync.Mutex
	rest  *REST
	proof func(ctx context.Context, ids []string) (map[string]bool, error) // which machines a spot reclaim ended
	// once, when set, is the durable fence of "a job is re-run at most once" (Claims.Take): one create-only claim for each
	// run and job name, holding the GitHub job id that was re-run, across restarts and listeners.
	once func(ctx context.Context, key, token string) error
	// note, when set, records on its machine a dispatch job a reclaim took (Fleet.TagLost), so a restart rebuilds it.
	note   func(ctx context.Context, j JobRef) error
	lost   map[string]lostJob // by key, so a job is run again at most once
	counts RerunCounts
	// held is when this process last asked a run to re-run, until GitHub has shown the run re-running: GitHub reads such a
	// run completed for a while after (Nov 28: 3 s later, so a sibling's re-run was refused 403), and it takes no other re-run.
	held map[runOf]time.Time
}

// runOf names a workflow run.
type runOf struct {
	owner, repo string
	id          int64
}

// rerunHold is the longest a run is held after a re-run request GitHub has not yet shown running.
const rerunHold = 10 * time.Minute

// RerunCounts is what the re-runner did since the last TakeCounts: the lost jobs it was given, the jobs a re-run request
// covered, the jobs it left because they were re-run once already, and the re-run requests that failed.
type RerunCounts struct {
	Lost, ReRun, Refused, Errors int
}

type lostJob struct {
	JobRef
	at     time.Time
	proven bool // a spot reclaim took its machine: AWS's notice, or EC2's state reason
	done   bool
}

func NewRerunner(rest *REST, proof func(context.Context, []string) (map[string]bool, error)) *Rerunner {
	return &Rerunner{rest: rest, proof: proof, lost: map[string]lostJob{}, held: map[runOf]time.Time{}}
}

// key names a lost job: its runner, which takes one job, or for an identity's job (which takes many) its machine.
func (j JobRef) key() string {
	if j.Instance != "" {
		return j.Instance
	}
	return j.Runner
}

// machine is the instance a lost job ran on.
func (j JobRef) machine() string {
	if j.Instance != "" {
		return j.Instance
	}
	return instanceOf(j.Runner)
}

// Add records a job lost with its machine; proven when AWS's notice already says a spot reclaim took the machine (or
// EC2's state did, for a dispatched job), or when no machine ran it, so its failure is superci's own. A dispatched job
// lost to a notice is failed before AWS takes its machine, often before EC2 could prove the reclaim; its run may
// complete first, so it carries its proof.
func (r *Rerunner) Add(j JobRef, now time.Time, proven bool) {
	if r.add(j, now, proven) && r.note != nil && j.Instance != "" && j.Reclaimed {
		go func() {
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			if err := r.note(ctx, j); err != nil {
				slog.Error("lost job tag", "machine", j.Instance, "run", j.RunID, "job", j.Name, "err", err.Error())
			}
		}()
	}
}

// add records a lost job, and says whether it is new.
func (r *Rerunner) add(j JobRef, now time.Time, proven bool) bool {
	proven = proven || j.Unrun || j.Reclaimed
	r.mu.Lock()
	defer r.mu.Unlock()
	if old, ok := r.lost[j.key()]; ok {
		if proven && !old.proven {
			old.proven = true
			r.lost[j.key()] = old
		}
		return false
	}
	r.lost[j.key()] = lostJob{JobRef: j, at: now, proven: proven}
	r.counts.Lost++
	slog.Warn("job lost with its machine", "owner", j.Owner, "repo", j.Repo, "run", j.RunID, "job", j.Name, "runner", j.Runner, "proven", proven)
	return true
}

// TakeCounts returns what the re-runner did since the last call.
func (r *Rerunner) TakeCounts() RerunCounts {
	if r == nil {
		return RerunCounts{}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	c := r.counts
	r.counts = RerunCounts{}
	return c
}

// Rebuild adds, after a start forgot the list, each job a spot notice found running: the listener tags a noticed
// machine with its job's run (superci-pull-noticed), so EC2 keeps the proof and the job for the hour it lists the
// machine after the reclaim.
func (r *Rerunner) Rebuild(jobs []JobRef, now time.Time) {
	for _, j := range jobs {
		r.add(j, now, true) // its machine holds its tag already
	}
	slog.Info("rebuilt lost jobs", "noticed", len(jobs))
}

// instanceOf is the machine a runner is named after: <set>-<instance id>[-<suffix>].
func instanceOf(runner string) string {
	i := strings.Index(runner, "-i-")
	if i < 0 {
		return ""
	}
	id, _, _ := strings.Cut(runner[i+3:], "-")
	return "i-" + id
}

func (r *Rerunner) Run(ctx context.Context) {
	for tick := time.NewTicker(time.Minute); ; {
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
		r.pass(ctx)
	}
}

// pass proves or drops each unproven lost job, and re-runs the proven ones whose run has completed, a run at a time.
func (r *Rerunner) pass(ctx context.Context) {
	r.mu.Lock()
	var todo []lostJob
	var unproven []string
	for name, j := range r.lost {
		switch {
		case j.done && time.Since(j.at) > 24*time.Hour, time.Since(j.at) > 8*time.Hour:
			delete(r.lost, name)
		case !j.done:
			todo = append(todo, j)
			if !j.proven {
				unproven = append(unproven, j.machine())
			}
		}
	}
	r.mu.Unlock()
	reclaimed := map[string]bool{}
	if len(unproven) > 0 {
		var err error
		if reclaimed, err = r.proof(ctx, unproven); err != nil {
			slog.Error("spot reclaim proof", "err", err.Error())
			return
		}
	}
	runs := map[runOf][]lostJob{}
	var order []runOf
	for _, j := range todo {
		if !j.proven && !reclaimed[j.machine()] {
			slog.Info("lost job not re-run: no spot reclaim took its machine", "run", j.RunID, "job", j.Name, "runner", j.Runner)
			r.settled(j)
			continue
		}
		j.proven = true
		k := runOf{j.Owner, j.Repo, j.RunID}
		if runs[k] == nil {
			order = append(order, k)
		}
		runs[k] = append(runs[k], j)
	}
	for _, k := range order {
		r.settleRun(ctx, runs[k])
	}
}

func (r *Rerunner) settled(j lostJob) {
	r.mu.Lock()
	defer r.mu.Unlock()
	j.done = true
	r.lost[j.key()] = j
}

// keep leaves a lost job for a later pass, with its proof.
func (r *Rerunner) keep(j lostJob) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.lost[j.key()] = j
}

func (r *Rerunner) count(f func(*RerunCounts)) {
	r.mu.Lock()
	defer r.mu.Unlock()
	f(&r.counts)
}

// owedJob is a lost job GitHub concluded failed, and its job in the run's latest attempt.
type owedJob struct {
	lostJob
	job RunJob
}

// settleRun settles the proven lost jobs of one run once the run has completed: a job GitHub did not conclude failed is
// left as it ended, and a job re-run once already is left too (once). When every job of the attempt a re-run would take
// is a lost one, one request re-runs them all; otherwise the first goes now and the others wait for the attempt it starts
// to complete, as GitHub takes no re-run while one runs. A run this process asked to re-run waits (held) until GitHub
// has shown it running.
func (r *Rerunner) settleRun(ctx context.Context, js []lostJob) {
	keep := func(js []lostJob) {
		for _, j := range js {
			r.keep(j)
		}
	}
	first := js[0]
	run := runOf{first.Owner, first.Repo, first.RunID}
	completed, err := r.rest.RunCompleted(ctx, first.Owner, first.Repo, first.RunID)
	r.mu.Lock()
	at, held := r.held[run]
	if err == nil && (!completed || time.Since(at) > rerunHold) {
		delete(r.held, run) // GitHub shows the attempt the request started, or never will
		held = false
	}
	r.mu.Unlock()
	if err != nil || !completed || held {
		keep(js)
		return
	}
	jobs, err := r.rest.RunJobs(ctx, first.Owner, first.Repo, first.RunID)
	if err != nil {
		keep(js)
		return
	}
	var owed []owedJob
	ids := map[int64]bool{}
	for _, j := range js {
		job, ok := jobOf(jobs, j.JobRef)
		if !ok || job.Conclusion != "failure" {
			slog.Info("lost job needs no re-run", "run", j.RunID, "job", j.Name, "conclusion", job.Conclusion)
			r.settled(j)
			continue
		}
		if ids[job.ID] { // two machines' loss of one job: the first speaks for it
			r.settled(j)
			continue
		}
		switch err := r.takeOnce(ctx, j.JobRef, job); {
		case err == nil:
			ids[job.ID] = true
			owed = append(owed, owedJob{j, job})
		case errors.Is(err, ErrClaimed):
			slog.Warn("lost job not re-run: it was re-run once already", "run", j.RunID, "job", job.Name, "job_id", job.ID)
			r.count(func(c *RerunCounts) { c.Refused++ })
			r.settled(j)
		default:
			slog.Error("re-run claim", "run", j.RunID, "job", job.Name, "err", err.Error())
			r.keep(j)
		}
	}
	if len(owed) == 0 {
		return
	}
	if len(owed) > 1 && onlyThese(jobs, ids) {
		err := r.rest.RerunFailedJobs(ctx, first.Owner, first.Repo, first.RunID)
		slog.Warn("re-ran lost job", "owner", first.Owner, "repo", first.Repo, "run", first.RunID, "jobs", len(owed), "err", errString(err))
		r.ran(owed, err)
		return
	}
	o := owed[0]
	err = r.rest.RerunJob(ctx, o.Owner, o.Repo, o.job.ID)
	slog.Warn("re-ran lost job", "owner", o.Owner, "repo", o.Repo, "run", o.RunID, "job", o.job.Name, "job_id", o.job.ID, "conclusion", o.job.Conclusion, "waiting", len(owed)-1, "err", errString(err))
	r.ran(owed[:1], err)
	for _, w := range owed[1:] {
		r.keep(w.lostJob)
	}
}

// ran settles the jobs a re-run request covered, or keeps them for the next pass when it failed. Either way the run is held:
// a request that failed may have landed, and GitHub refuses another while one runs.
func (r *Rerunner) ran(owed []owedJob, err error) {
	r.mu.Lock()
	r.held[runOf{owed[0].Owner, owed[0].Repo, owed[0].RunID}] = time.Now()
	r.mu.Unlock()
	r.count(func(c *RerunCounts) {
		if err != nil {
			c.Errors++
		} else {
			c.ReRun += len(owed)
		}
	})
	for _, o := range owed {
		if err != nil {
			r.keep(o.lostJob)
		} else {
			r.settled(o.lostJob)
		}
	}
}

// onlyThese says whether every job of the attempt that "re-run failed jobs" would take is one of ids.
func onlyThese(jobs []RunJob, ids map[int64]bool) bool {
	for _, j := range jobs {
		switch j.Conclusion {
		case "success", "skipped", "neutral", "":
		default:
			if !ids[j.ID] {
				return false
			}
		}
	}
	return true
}

// jobOf finds a lost job in its run's latest attempt: by its runner's name and, for an identity's job (an identity takes
// many jobs of a run), by its name.
func jobOf(jobs []RunJob, j JobRef) (RunJob, bool) {
	for _, job := range jobs {
		if job.RunnerName == j.Runner && (j.Instance == "" || sameJobName(j.Name, job.Name)) {
			return job, true
		}
	}
	return RunJob{}, false
}

// sameJobName says whether a lost job's name, which a tag may have clipped (clipTag), is the job's.
func sameJobName(lost, name string) bool {
	if cut, clipped := strings.CutSuffix(lost, "…"); clipped && len([]rune(lost)) == tagValueMax {
		return strings.HasPrefix(name, cut)
	}
	return lost == name
}

// takeOnce takes the job's once claim for the GitHub job about to be re-run. nil: this job id holds it (made now, or by
// a request whose answer, or whose process, was lost: GitHub's latest attempt still holding this job, failed, in a
// completed run, says that request did not land). ErrClaimed: another job id of the same run and name holds it, so the
// job was re-run once already.
func (r *Rerunner) takeOnce(ctx context.Context, j JobRef, job RunJob) error {
	if r.once == nil {
		return nil
	}
	return r.once(ctx, onceKey(j.Owner, j.Repo, j.RunID, job.Name), strconv.FormatInt(job.ID, 10))
}

// onceKey names a job's once claim: its run and its name, which a re-run keeps and a new job id does not.
func onceKey(owner, repo string, run int64, name string) string {
	sum := sha256.Sum256([]byte(name))
	return fmt.Sprintf("rerun-%s.%s.%d-%s", owner, repo, run, hex.EncodeToString(sum[:8]))
}
