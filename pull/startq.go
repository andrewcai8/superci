package main

import (
	"cmp"
	"context"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// A region's resumes share one queue (startQueue), so a burst of them costs a bounded number of StartInstances calls.
// EC2's request bucket for StartInstances holds 5 and refills 2 a second for this account (measured, Nov 29). Each
// launcher round of each set used to make its own call, up to one every 300 ms per set: Nov 28 09:06Z sent 176 in a
// minute in us-east-1 and EC2 refused 76 of them as RequestLimitExceeded. A refused resume waits out its retries, and
// past resumeLate its sleeper goes back to sleep and its job waits for a cold launch.
//
// The queue paces the region's calls: at most startBurst at once after a quiet spell, then one each startEvery (EC2's
// refill), however fast resumes arrive. A call takes every resume waiting, up to powerBatch, so what arrives while one
// waits for its turn shares the next call. A resume asked of an idle queue goes at once.
//
// Each machine asked is one startAsk, and it has exactly one outcome, sent once on done:
//   - nil: EC2 took the call that named it;
//   - EC2's refusal of it (capacity, quota, its state): a call EC2 refuses whole names no machine, so a refused call of
//     several pools (zone and type) is asked again pool by pool, a pool EC2 refuses for capacity or quota is refused
//     for every machine of it, and any other refusal takes out the machine EC2's message names (halving the call
//     when it names none);
//   - noAnswer (its caller's context ended): it was never sent, as when throttles held it in the queue past its time, or
//     the one call naming it had no answer by the time every caller in it gave up. EC2 started none of the first.
//
// A throttle (or EC2's own fault) puts the call's machines back at the head of the queue, unanswered, and holds the
// region's calls for a jittered backoff. An ask in a call cannot be withdrawn: its caller waits for that call's answer,
// so a caller never returns while a call for one of its machines is out, and a machine sent back to sleep is never
// started behind its back.
const (
	// startEvery is the pace of a region's StartInstances calls: one per refill of EC2's bucket (2 a second).
	startEvery = 500 * time.Millisecond
	// startBurst is how many calls may go at once after a quiet spell: under EC2's 5, so the bucket keeps some for a
	// throttled call's retry and any other caller of the account.
	startBurst = 3
	// startCallLate bounds one StartInstances call; its callers' own contexts end it sooner (resumeLate).
	startCallLate = 30 * time.Second
	// startBackoffMax is the longest a throttle holds the region's calls.
	startBackoffMax = 4 * time.Second
)

// startAsk is one machine's resume in its region's queue.
type startAsk struct {
	ctx   context.Context // the caller's: once it ends an ask not yet sent is not sent (noAnswer)
	id    string
	pool  string // its zone and type: a stopped machine starts only there, so a capacity refusal is the pool's
	asked time.Time
	sent  bool       // in a call now: only that call's answer settles it
	over  bool       // settled
	done  chan error // its one outcome (buffered)
}

// startQueue is one region's resumes waiting for their StartInstances call, and the calls' pacing.
type startQueue struct {
	mu      sync.Mutex
	power   powerAPI
	region  string
	every   time.Duration
	wait0   time.Duration // the first backoff after a throttle
	waiting []*startAsk   // asked, not in a call, in the order asked
	splits  [][]*startAsk // parts of a refused call, each asked alone, before waiting
	running bool          // run is pacing calls
	tokens  float64       // calls that may go now (at most startBurst)
	last    time.Time     // when tokens was counted
	hold    time.Time     // no call before this: a throttle's backoff
	backoff time.Duration
	why     string // the last throttle, for an ask that runs out of time in the queue
}

// startQueue is a region's resume queue, made at its first resume.
func (f *Fleet) startQueue(region string) *startQueue {
	r := f.Region(region)
	if r == nil || r.power == nil {
		return nil
	}
	f.startMu.Lock()
	defer f.startMu.Unlock()
	if f.starts == nil {
		f.starts = map[string]*startQueue{}
	}
	q := f.starts[region]
	if q == nil {
		q = &startQueue{power: r.power, region: region, every: cmp.Or(f.startEvery, startEvery), wait0: cmp.Or(f.powerWait, 250*time.Millisecond),
			tokens: startBurst, last: time.Now()}
		f.starts[region] = q
	}
	return q
}

// Start resumes hibernated machines of one region through the region's queue, and returns once each has its outcome:
// the machines EC2 refused, with why, and those not sent before ctx ended (noAnswer). A throttle never refuses one.
func (f *Fleet) Start(ctx context.Context, region string, ms []*Machine) map[string]error {
	failed := map[string]error{}
	q := f.startQueue(region)
	if q == nil {
		for _, m := range ms {
			failed[m.ID] = fmt.Errorf("no region %q", region)
		}
		return failed
	}
	now := time.Now()
	asks := make([]*startAsk, len(ms))
	for i, m := range ms {
		asks[i] = &startAsk{ctx: ctx, id: m.ID, pool: m.AZ + "/" + m.Type, asked: now, done: make(chan error, 1)}
	}
	q.add(asks)
	note := func(a *startAsk, err error) {
		if err != nil {
			failed[a.id] = err
		}
	}
	for i, a := range asks {
		select {
		case err := <-a.done:
			note(a, err)
		case <-ctx.Done():
			q.withdraw(asks[i:])
			for _, b := range asks[i:] {
				note(b, <-b.done)
			}
			return failed
		}
	}
	return failed
}

func (q *startQueue) add(asks []*startAsk) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.waiting = append(q.waiting, asks...)
	q.kick()
}

// kick starts the queue's pacing when it is not running. The caller holds the lock.
func (q *startQueue) kick() {
	if !q.running {
		q.running = true
		go q.run()
	}
}

// finish settles an ask once. The caller holds the lock.
func (q *startQueue) finish(a *startAsk, err error) {
	if a.over {
		return
	}
	a.over, a.sent = true, false
	a.done <- err
}

// unsent is the outcome of an ask whose caller's time ended before it was sent.
func (q *startQueue) unsent(a *startAsk) error {
	why := "waiting for its turn in the region's StartInstances calls"
	if q.why != "" {
		why += " (last throttle: " + q.why + ")"
	}
	return fmt.Errorf("%w: not sent, %s", cmp.Or(a.ctx.Err(), context.DeadlineExceeded), why)
}

// withdraw settles the asks not in a call as never sent. The caller's ctx has ended.
func (q *startQueue) withdraw(asks []*startAsk) {
	q.mu.Lock()
	defer q.mu.Unlock()
	for _, a := range asks {
		if !a.sent {
			q.finish(a, q.unsent(a))
		}
	}
	q.prune()
}

// prune settles the waiting asks whose callers have given up and drops every settled one. The caller holds the lock.
func (q *startQueue) prune() {
	gone := func(a *startAsk) bool {
		if !a.over && a.ctx.Err() != nil {
			q.finish(a, q.unsent(a))
		}
		return a.over
	}
	q.waiting = slices.DeleteFunc(q.waiting, gone)
	for i := range q.splits {
		q.splits[i] = slices.DeleteFunc(q.splits[i], gone)
	}
	q.splits = slices.DeleteFunc(q.splits, func(p []*startAsk) bool { return len(p) == 0 })
}

// run sends the queue's calls at its pace until nothing waits.
func (q *startQueue) run() {
	for {
		q.mu.Lock()
		q.prune()
		if len(q.waiting) == 0 && len(q.splits) == 0 {
			q.running = false
			q.mu.Unlock()
			return
		}
		now := time.Now()
		q.tokens = min(startBurst, q.tokens+float64(now.Sub(q.last))/float64(q.every))
		q.last = now
		wait := q.hold.Sub(now)
		if q.tokens < 1 {
			wait = max(wait, time.Duration((1-q.tokens)*float64(q.every)))
		}
		if wait > 0 {
			q.mu.Unlock()
			time.Sleep(wait)
			continue
		}
		q.tokens--
		var batch []*startAsk
		split := len(q.splits) > 0
		if split {
			batch, q.splits = q.splits[0], q.splits[1:]
		} else {
			n := min(len(q.waiting), powerBatch)
			batch, q.waiting = slices.Clone(q.waiting[:n]), slices.Clone(q.waiting[n:])
		}
		for _, a := range batch {
			a.sent = true
		}
		q.mu.Unlock()
		go q.send(batch, split)
	}
}

// send makes one StartInstances call for batch. It ends when its answer comes, at startCallLate, or when every caller
// with a machine in it has given up.
func (q *startQueue) send(batch []*startAsk, split bool) {
	ctx, cancel := context.WithTimeout(context.Background(), startCallLate)
	defer cancel()
	var left atomic.Int64
	left.Store(int64(len(batch)))
	ids := make([]string, len(batch))
	oldest := batch[0].asked
	for i, a := range batch {
		ids[i] = a.id
		if a.asked.Before(oldest) {
			oldest = a.asked
		}
		stop := context.AfterFunc(a.ctx, func() {
			if left.Add(-1) == 0 {
				cancel()
			}
		})
		defer stop()
	}
	started := time.Now()
	out, err := q.power.StartInstances(ctx, &ec2.StartInstancesInput{InstanceIds: ids})
	slog.Info("start", "region", q.region, "machines", len(ids), "queued_ms", started.Sub(oldest).Milliseconds(), "ms", time.Since(started).Milliseconds(),
		"split", split, "err", errString(err))
	q.answer(batch, split, out, err)
}

// answer settles a call's asks from EC2's answer, or puts them back to be asked again (throttled, or refused whole for
// a machine or pool that is not each of them).
func (q *startQueue) answer(batch []*startAsk, split bool, out *ec2.StartInstancesOutput, err error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	again := func(parts ...[]*startAsk) {
		for _, a := range batch {
			a.sent = false
		}
		q.splits = append(parts, q.splits...)
		q.prune()
		q.kick()
	}
	switch {
	case err == nil:
		q.backoff = 0
		states := map[string]ec2types.InstanceStateName{}
		if out != nil {
			for _, s := range out.StartingInstances {
				if s.CurrentState != nil {
					states[aws.ToString(s.InstanceId)] = s.CurrentState.Name
				}
			}
		}
		for _, a := range batch {
			q.finish(a, notStarting(a.id, states[a.id]))
		}
	case retryable(err):
		q.backoff = min(max(q.wait0, 2*q.backoff), startBackoffMax)
		q.tokens, q.hold, q.why = 0, time.Now().Add(q.backoff/2+rand.N(q.backoff/2+1)), errString(err)
		slog.Warn("start throttled: asked again", "region", q.region, "machines", len(batch), "backoff_ms", q.backoff.Milliseconds(), "err", errString(err))
		if split {
			again(batch)
		} else {
			for _, a := range batch {
				a.sent = false
			}
			q.waiting = append(slices.Clone(batch), q.waiting...)
			q.prune()
			q.kick()
		}
	case noAnswer(err), len(batch) == 1:
		for _, a := range batch {
			q.finish(a, err)
		}
	case len(poolsOf(batch)) > 1:
		again(poolsOf(batch)...)
	case capacityShort(err), quotaShort(err):
		// The pool's room or the account's quota, which every machine of the pool shares: EC2 started none of the call.
		for _, a := range batch {
			q.finish(a, err)
		}
	default:
		// EC2 names the machine a state refusal is about ("The instance 'i-…' is not in a state from which it can be
		// started"): it alone is refused, and the rest asked again in one call. A message naming none is halved.
		named := instanceID.FindAllString(err.Error(), -1)
		rest := slices.DeleteFunc(slices.Clone(batch), func(a *startAsk) bool { return slices.Contains(named, a.id) })
		switch {
		case len(rest) == len(batch):
			h := len(batch) / 2
			again(slices.Clone(batch[:h]), slices.Clone(batch[h:]))
		default:
			for _, a := range batch {
				if slices.Contains(named, a.id) {
					q.finish(a, err)
				}
			}
			if len(rest) > 0 {
				again(rest)
			}
		}
	}
}

// poolsOf is batch by pool, in the order each pool first appears.
func poolsOf(batch []*startAsk) [][]*startAsk {
	var parts [][]*startAsk
	at := map[string]int{}
	for _, a := range batch {
		i, ok := at[a.pool]
		if !ok {
			i = len(parts)
			at[a.pool] = i
			parts = append(parts, nil)
		}
		parts[i] = append(parts[i], a)
	}
	return parts
}

// notStarting is a machine's part of a StartInstances EC2 took: none when it lists the machine pending or running, or
// does not list it; a machine it lists in another state was not started.
func notStarting(id string, state ec2types.InstanceStateName) error {
	switch state {
	case "", ec2types.InstanceStateNamePending, ec2types.InstanceStateNameRunning:
		return nil
	}
	return fmt.Errorf("EC2 took the start but lists %s %s", id, state)
}
