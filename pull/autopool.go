package main

import (
	"errors"
	"fmt"
	"math"
	"slices"
	"time"
)

// Autopool sizes a dispatch set's running pool from its own recent jobs instead of an operator's pin (README, "The
// running pool follows demand"). Each setPools tick (15 s) the target is:
//   - need: meter.burst's count without its hold, the jobs that arrived within the set's launch time up to each job of
//     the last window, at the quantile: the pool that gives that share of the window's jobs a ready machine, given
//     that each job's own replacement launches cold and is ready one launch time later. With no hibernated reserve
//     every launch is cold, so the launch time is a cold boot's and the pool leads demand by one.
//   - Up at once: a pool short of need is raised to it on this tick.
//   - Down with hysteresis: only once need has stayed below the pool for down_after, and then by at most down_step of
//     the pool a down_every, so a queue's tail and the gaps between a push's runs do not flap the pool. The pool never
//     goes below need.
//   - Idle: once the set has had no job for idle_after it is 0 at once (0, as shipped, keeps the pool for the window).
//   - Bounds: within the hour's pools.<label> floor and cap, the floor only while a job came within the window.
//
// by_size tunes the quantile and window of one size over the rule's own (zero keeps the rule's).
//
// Scale-down never ends a machine mid-job: the pool is only a target. surplus (dset.go) ends machines with no job,
// booting or waiting, that have been past desired for 20 s, and desired always counts every job waiting or running.
// The spend's cap and hard stop bound the pool as they bound a pin's (desired, Deficit).
//
// A size autopool names also takes autoscale's draw rule (toResume): only a job that would wait resumes a sleeper, and
// the pool's own top-ups launch cold. Its hibernated reserve is untouched: sizes.<label>.hibernated, or autoscale's
// profile where autoscale.sizes names the size too. As shipped the reserve is 0, so nothing resumes. A pin
// (POST /override?set=&pool=) sets the pool over the rule and takes the set back to main's draw rule, where the pool's
// whole shortfall resumes sleepers, until the config changes or the listener restarts; the rule goes on measuring
// under it, so dropping the pin (pool=-1) returns at once to what demand asks and to its draw rule.
type AutoPoolRule struct {
	Sizes    []string `json:"sizes"`
	Quantile float64  `json:"quantile"`
	// WindowMinutes is the jobs need is measured over: long enough that a quiet few minutes between pushes does not read
	// as no demand.
	WindowMinutes    int     `json:"window_minutes"`
	DownAfterSeconds int     `json:"down_after_seconds"`
	DownStep         float64 `json:"down_step"`
	DownEverySeconds int     `json:"down_every_seconds"`
	// IdleAfterSeconds is how long a set with no job keeps a pool; 0 keeps it for the window.
	IdleAfterSeconds int `json:"idle_after_seconds"`
	// BySize tunes the rule for one size it names.
	BySize map[string]AutoPoolTuning `json:"by_size"`
}

// AutoPoolTuning is one size's quantile and window, each over the rule's own where set.
type AutoPoolTuning struct {
	Quantile      float64 `json:"quantile"`
	WindowMinutes int     `json:"window_minutes"`
}

// For is the rule the size follows: the rule with the size's by_size tuning over it.
func (r AutoPoolRule) For(label string) AutoPoolRule {
	t := r.BySize[label]
	if t.Quantile != 0 {
		r.Quantile = t.Quantile
	}
	if t.WindowMinutes != 0 {
		r.WindowMinutes = t.WindowMinutes
	}
	return r
}

// On says whether autopool sizes the size's running pool.
func (r AutoPoolRule) On(label string) bool { return slices.Contains(r.Sizes, label) }

func (r AutoPoolRule) window() time.Duration { return time.Duration(r.WindowMinutes) * time.Minute }
func (r AutoPoolRule) downAfter() time.Duration {
	return time.Duration(r.DownAfterSeconds) * time.Second
}
func (r AutoPoolRule) downEvery() time.Duration {
	return time.Duration(r.DownEverySeconds) * time.Second
}
func (r AutoPoolRule) idleAfter() time.Duration {
	return time.Duration(r.IdleAfterSeconds) * time.Second
}

func (r AutoPoolRule) validate(sizes map[string]SizeConfig) error {
	for _, l := range r.Sizes {
		s, ok := sizes[l]
		if !ok || !s.Dispatch {
			return fmt.Errorf("config: autopool names %s, which is not a dispatch size", l)
		}
	}
	for l, t := range r.BySize {
		if !r.On(l) {
			return fmt.Errorf("config: autopool.by_size tunes %s, which autopool.sizes does not name", l)
		}
		if t.Quantile < 0 || t.Quantile > 1 || t.WindowMinutes < 0 {
			return fmt.Errorf("config: autopool.by_size.%s needs a quantile in (0, 1] and window_minutes of 1 or more where set", l)
		}
	}
	if len(r.Sizes) == 0 {
		return nil
	}
	if r.Quantile <= 0 || r.Quantile > 1 || r.WindowMinutes < 1 || r.DownAfterSeconds < 0 || r.DownStep <= 0 || r.DownStep > 1 || r.DownEverySeconds < 0 || r.IdleAfterSeconds < 0 {
		return errors.New("config: autopool needs a quantile in (0, 1], window_minutes of 1 or more, down_step in (0, 1] and down_after_seconds, down_every_seconds and idle_after_seconds of 0 or more")
	}
	return nil
}

// followed is a set's autopool state: the pool it holds, since when need has been below it, and its last step down.
type followed struct {
	on bool
	// pinned says the operator pins the set's pool (setPools): the set keeps measuring, but draws as main does.
	pinned bool
	target int
	below  time.Time
	down   time.Time
}

// SetFollow turns autopool on or off for the set: on, only a job that would wait draws a sleeper (toResume), unless
// pinned, when the set draws as main does. Off, its state is dropped, so turning it on again starts from need.
func (st *DispatchSet) SetFollow(on, pinned bool) {
	st.mu.Lock()
	defer st.mu.Unlock()
	if !on {
		st.follow = followed{}
		return
	}
	st.follow.on, st.follow.pinned = true, pinned
}

// Follow is the running pool autopool's rule holds at now (AutoPoolRule), within floor and top: the hour's bounds.
func (st *DispatchSet) Follow(now time.Time, r AutoPoolRule, floor, top int) int {
	st.mu.Lock()
	defer st.mu.Unlock()
	f := &st.follow
	if q := r.idleAfter(); q > 0 && now.Sub(maxTime(st.last, st.started)) > q {
		f.target, f.below = 0, time.Time{}
		return st.held1(now, 0)
	}
	need := st.burstAt(now, r.window(), r.Quantile, st.launchTime(launchDefault))
	need = max(need, st.carriedIn(now, st.started, PoolRule{WindowMinutes: r.WindowMinutes}))
	if need > 0 {
		need = max(need, floor)
	}
	need = min(need, top)
	switch {
	case need >= f.target:
		f.target, f.below = need, time.Time{}
	case f.below.IsZero():
		f.below = now
	}
	if need < f.target && now.Sub(f.below) >= r.downAfter() && now.Sub(f.down) >= r.downEvery() {
		step := max(1, int(math.Floor(float64(f.target)*r.DownStep)))
		f.target, f.down = max(need, f.target-step), now
	}
	f.target = min(f.target, top) // a cap is a spend guard: it bounds the pool at once
	return st.held1(now, f.target)
}

// held1 keeps the pool as the one held burst, so Carry saves it across a restart, and returns it.
func (st *DispatchSet) held1(now time.Time, n int) int {
	st.held = append(st.held[:0], heldPool{now, n})
	return n
}
