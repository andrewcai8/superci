package main

import (
	"cmp"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// A hibernated machine holds what it had when it was hydrated: the checkout, the dependency caches and the pins of that
// hour, and the agent and boot.sh of the release that launched it. The longer it sleeps, the more a job on it must fetch
// again, and the longer an old agent serves after a release. So a machine asleep has a maximum age (hibLimit, under 8 h), and
// one asleep on an old release (an image, or a launch template version, the set no longer launches) is ended the same
// way. An ended machine is refilled by BackDeficit as any pool machine is.
//
// Only a machine asleep (mHibernated) is ended for this. One awake (booting, resuming, waiting, running a job) or going to
// sleep is not: its age is a reason to end it nowhere else, and a job holds it until it is over.

const (
	// hibMaxAge is the age no limit passes, however large max_age_hours is, and hibSpread the width of the window the limits
	// fill (hibLimitWithin). The pool fills all at once when it is turned on (240 machines in a burst for superci-4cpu), so
	// one shared limit would end and refill every machine in one tick and leave the pool near empty while the refill boots.
	// Spread over this hour, the endings come at about H/60 a minute.
	hibMaxAge = 8 * time.Hour
	hibSpread = time.Hour
	// hibIdleWait is the grace a resumed machine is given before Reconcile's age bound can end it idle. It is not how
	// long an idle machine waits: the agent's wait window (agent.py, Config.wait_window, 900 s) bounds the time without a
	// connection (its outage clock restarts on every frame, and the dispatcher pings a connected machine every 20 s), so a
	// connected idle machine waits until surplus or Reconcile ends it. 15 minutes is a resumed machine's time to take a job.
	hibIdleWait = 15 * time.Minute
	// hibResumeMargin is how far under max_age_hours a limit ends. Reconcile ends an idle machine "waited past its age" once
	// its age passes max_age_hours, and a sleeper's age is its time since launch, so a machine resumed at its limit is still
	// inside max_age_hours for its resume (resumeLate: it asks /work within that or is ended) and then hibIdleWait more: it
	// has at least that long to take a job before the bound can end it. At 8 h the limit ends at 7 h 44 m 30 s. A ceiling
	// under 31 minutes (twice the margin) leaves ceiling/2 of grace instead (hibLimitBounds ends the window at its half).
	hibResumeMargin = resumeLate + hibIdleWait
	// hibStartHold is how long a set that has just started ends no sleeper for its age or a release: the cap's window is in
	// memory, so a restart would otherwise begin a fresh one, and a crash loop would end a cap's worth at each start.
	hibStartHold = time.Minute
	// hibWarmMinutes is how long a replacement takes to be asleep: a CreateFleet (seconds), boot and hydration (47 s in the
	// lab), the hibernation (7 to 36 s) and the listing that shows it stopped. Two minutes is past all of them.
	hibWarmMinutes = 2
)

// hibLimit is the age at which a machine asleep is too old under max_age_hours 8: from a hash of its instance id, in
// hibLimitBounds(8 h) = [6 h 44 m 30 s, 7 h 44 m 30 s). The same id has the same limit in every process and after a restart,
// and ids launched in one second do not share one.
func hibLimit(id string) time.Duration { return hibLimitWithin(id, hibMaxAge) }

// hibLimitBounds is the window a machine's limit falls in under a ceiling, the listener's max_age_hours (0 is 8 h): an hour
// (hibSpread) ending hibResumeMargin under the ceiling, and no later than hibMaxAge. A ceiling of 8 h gives [6 h 44 m 30 s,
// 7 h 44 m 30 s), one of 4 h [2 h 44 m 30 s, 3 h 44 m 30 s), one of 20 h [7 h, 8 h). A ceiling too short for the margin ends
// at its half, and the window is at most half of its end.
func hibLimitBounds(ceiling time.Duration) (lo, hi time.Duration) {
	if ceiling <= 0 {
		ceiling = hibMaxAge
	}
	hi = min(hibMaxAge, max(ceiling-hibResumeMargin, ceiling/2))
	return hi - min(hibSpread, hi/2), hi
}

// hibLimitWithin is a machine's limit under a ceiling (hibLimitBounds). A machine resumed within its limit is not ended idle
// by Reconcile before it has waited its window, so no machine is resumed so late that the bound would end it at once.
func hibLimitWithin(id string, ceiling time.Duration) time.Duration {
	lo, hi := hibLimitBounds(ceiling)
	if hi <= lo {
		return hi
	}
	sum := sha256.Sum256([]byte("superci-pull-hib-age/" + id))
	return lo + time.Duration(binary.BigEndian.Uint64(sum[:8])%uint64(hi-lo))
}

// SetMaxAge gives the set the listener's max_age_hours, read each time a limit is computed so a config reload applies.
func (st *DispatchSet) SetMaxAge(f func() time.Duration) { st.mu.Lock(); st.maxAge = f; st.mu.Unlock() }

// limit is the age past which a machine asleep is too old: hibLimitWithin the set's max_age_hours. The caller holds the lock.
func (st *DispatchSet) limit(id string) time.Duration {
	if st.maxAge == nil {
		return hibLimit(id)
	}
	return hibLimitWithin(id, st.maxAge())
}

// hibExpireCap is the most machines of one set ended for age or a release in a minute: H/30, at least 1.
//   - A burst of H machines born together has limits spread over the hour, so about H/60 of them end a minute. The cap is
//     twice that, so a minute the hash crowds does not build a backlog that stays past its age.
//   - While a replacement warms (hibWarmMinutes) the asleep count is short by what was ended meanwhile: at most
//     cap × hibWarmMinutes = H/15, 7% of the pool (16 of 240, 10 of 150). The pool is sized with more slack than that.
//   - A new image or template version makes every machine stale at once. At H/30 a minute the whole pool is replaced in
//     30 minutes, within the hour a release should take, and the refill (one CreateFleet a type for what is short) is
//     asked for no more than H/30 machines a minute of it.
func hibExpireCap(hibernated int) int { return max(1, (hibernated+29)/30) }

// born is when the machine was first launched, as best known: EC2's root attach time once a listing has shown it, the
// time this process launched it before, and its LaunchTime (which moves on every start) for a machine whose listing had
// no root volume.
func (m *dmachine) born() time.Time {
	if !m.Born.IsZero() {
		return m.Born
	}
	return m.Launched
}

// rootAttached is when an instance's root volume was attached, from its listing. A volume stays attached across a stop
// and a start (hibernation is a stop), so unlike LaunchTime, which EC2 sets again on each start, it keeps the first
// launch's time. A machine launched here and one adopted from a listing get the same value, since both read it from EC2.
// With no mapping for the root device it is the earliest attachment of any EBS volume; with none, zero.
func rootAttached(i ec2types.Instance) time.Time {
	var first time.Time
	for _, bd := range i.BlockDeviceMappings {
		if bd.Ebs == nil || bd.Ebs.AttachTime == nil {
			continue
		}
		at := aws.ToTime(bd.Ebs.AttachTime)
		if bd.DeviceName != nil && aws.ToString(bd.DeviceName) == aws.ToString(i.RootDeviceName) {
			return at
		}
		if first.IsZero() || at.Before(first) {
			first = at
		}
	}
	return first
}

// bornImage is a machine's birth and image after a listing of it: the listing's, when it has them.
func bornImage(have, listed *Machine) (time.Time, string) {
	born, image := have.Born, have.Image
	if !listed.Born.IsZero() {
		born = listed.Born
	}
	if listed.Image != "" {
		image = listed.Image
	}
	return born, image
}

// pins is the image and launch template version a hibernated pool's machine of a type launches from in a region now
// (empty when unknown: that rule is then not applied).
func (sf *SetFleet) pins(region, typ string) (image, version string) {
	if r := sf.fleet.Region(region); r != nil {
		image = r.image
	}
	if sr := sf.regions[region]; sr != nil {
		version = sr.hib[typ].version
	}
	return image, version
}

// hibState is what a machine asleep is: fresh, on an old release, or past its age.
type hibState int

const (
	hibFresh   hibState = iota
	hibStale            // on an image, or a launch template version that boots other data, than the set launches now
	hibPastAge          // slept past its limit
)

// sleptTooLong says whether a machine asleep is past its age, or on an old release, and so is to be ended. A set that
// keeps no pool applies none of it: its machines end as its surplus (backSurplus). The caller holds the lock.
func (st *DispatchSet) sleptTooLong(m *dmachine, now time.Time) hibState {
	if st.backTarget() == 0 {
		return hibFresh
	}
	if now.Sub(m.born()) >= st.limit(m.ID) {
		return hibPastAge
	}
	if st.staleRelease(m) != "" {
		return hibStale
	}
	return hibFresh
}

// staleRelease says why a machine launched from an older release than the set launches now is stale, or "". A machine
// whose image or version is unknown is not. A machine of a type the set no longer launches is: its pool has no template
// or version to compare it with (pins), so without this it would be neither stale nor past its age for hours, and Draw
// would serve jobs on it ahead of nothing (a type that left a size in a config release: superci-8cpu's trial, Nov 28).
func (st *DispatchSet) staleRelease(m *dmachine) string {
	if len(st.spec.Types) > 0 && m.Type != "" && !slices.Contains(st.spec.Types, m.Type) {
		return fmt.Sprintf("its type %s is no longer one of the set's", m.Type)
	}
	if st.pins == nil {
		return ""
	}
	image, version := st.pins(m.Region, m.Type)
	if image != "" && m.Image != "" && m.Image != image {
		return fmt.Sprintf("it slept on image %s, and the set now launches %s", m.Image, image)
	}
	// A launch template version is stale by what it boots, not by its number (bootdata.go): a version made for the same data
	// (a release that changed nothing a sleeper boots) keeps its sleepers, and one whose version is not known is not stale.
	if st.boots != nil && m.Template != "" && m.Template != version {
		if same, known := st.boots(m.Region, m.Type, m.Template); known && !same {
			return fmt.Sprintf("it slept on launch template version %s, which boots other data than version %s, the set now launches", m.Template, version)
		}
	}
	return ""
}

// hibCand is a machine asleep Draw may resume, with its state assessed once (an assessment hashes its id and reads the
// listener's config, so it is not made again at every comparison of the sort).
type hibCand struct {
	m     *dmachine
	state hibState
	rank  int // its type's place in the size's types: the first type's sleepers are drawn first (hibice.go)
}

// drawOrder is the order Draw resumes machines in: one on the release the set launches now before an old one, then the
// oldest first. A machine on an old release is still a working machine, as every machine of the set was before the
// release, so it serves a job when no fresh one is asleep; the cap ends it soon enough, and ordering it last keeps a
// release from emptying the pool the jobs draw on.
func drawOrder(a, b hibCand) int {
	return cmp.Or(cmp.Compare(a.state, b.state), cmp.Compare(a.rank, b.rank), a.m.born().Compare(b.m.born()), strings.Compare(a.m.ID, b.m.ID))
}

// staleRoom is how many machines on an old release may be ended now, before the cap. A release whose machines cannot
// hibernate must not drain the pool that works, so the pool is only turned over as the new release proves itself:
//   - none while the breaker is open, or no machine of the pool has gone to sleep since it last opened (hibProven): the
//     refill that would replace them is held or limited to a probe;
//   - until a machine of the current release is asleep, no more than hibProbe of them are alive in the pool or on their way,
//     counting the slots left open for them, which is the probe a new release is given;
//   - then the cap alone.
//
// A release is decided per region and type (pins), so its proof is too: only a machine of the stale one's region and type
// counts. A current sleeper of another type, or of the same type in another region, proves nothing for it (#99's round-2
// verifier: 30 stale m8azn.xlarge sleepers beside one current m8a.large made the room 31, not the probe). The launches
// reserved and the slots left open are counted for every pool, which only holds the endings back further.
//
// A machine past its age is not held by any of this. The caller holds the lock.
func (st *DispatchSet) staleRoom(now time.Time, region, typ string) int {
	if now.Before(st.breakerUntil) || !st.hibProven {
		return 0
	}
	alive := 0
	for _, k := range st.backReserved {
		alive += k // launched for the pool, not yet seen: of the current release
	}
	for _, m := range st.machines {
		if m.back && m.phase != mEnding && m.Region == region && m.Type == typ && st.staleRelease(m) == "" {
			if m.phase == mHibernated {
				return len(st.machines)
			}
			alive++
		}
	}
	// The slots an ending opens are the probe too, until the refill takes them: two endings in one tick are not one slot.
	return max(0, hibProbe-alive-max(0, st.backTarget()-st.backLive()))
}

// expireAsleep ends the machines asleep that are past their age or on an old release, at most hibExpireCap in any minute
// of this set: the most overdue first, those past their age before those on an old release (as far as staleRoom lets).
// The rest wait for the next tick, asleep, and Draw leaves a past-age one alone meanwhile. A set ends none in its first
// minute (hibStartHold). The caller holds the lock.
func (st *DispatchSet) expireAsleep(now time.Time) {
	if !st.ready() || now.Sub(st.started) < hibStartHold {
		return
	}
	type due struct {
		m     *dmachine
		state hibState
		over  time.Duration // how long past its limit, or for an old release how long it has slept
	}
	var over []due
	for _, m := range st.machines {
		if m.back && m.phase == mHibernated {
			switch s := st.sleptTooLong(m, now); s {
			case hibPastAge:
				over = append(over, due{m, s, now.Sub(m.born()) - st.limit(m.ID)})
			case hibStale:
				over = append(over, due{m, s, now.Sub(m.born())})
			}
		}
	}
	if len(over) == 0 {
		return
	}
	st.endedAt = slices.DeleteFunc(st.endedAt, func(at time.Time) bool { return now.Sub(at) >= time.Minute })
	room := max(0, hibExpireCap(st.hibernated)-len(st.endedAt))
	slices.SortFunc(over, func(a, b due) int {
		return cmp.Or(cmp.Compare(b.state, a.state), cmp.Compare(b.over, a.over), strings.Compare(a.m.ID, b.m.ID))
	})
	// By region and type, as each release is decided (staleRoom), and before anything ends: a current sleeper past its age
	// is proof of its release until this tick ends it.
	staleLeft := map[string]int{}
	for _, d := range over {
		pool := d.m.Region + "/" + d.m.Type
		if _, seen := staleLeft[pool]; d.state == hibStale && !seen {
			staleLeft[pool] = st.staleRoom(now, d.m.Region, d.m.Type)
		}
	}
	for _, d := range over {
		if room <= 0 {
			break
		}
		if d.state == hibStale {
			pool := d.m.Region + "/" + d.m.Type
			if staleLeft[pool] <= 0 {
				continue
			}
			staleLeft[pool]--
		}
		room--
		st.endedAt = append(st.endedAt, now)
		if d.state == hibPastAge {
			st.counts.ExpiredAge++
			st.end(d.m, "it slept past its maximum age")
			continue
		}
		st.counts.ExpiredImage++
		st.end(d.m, st.staleRelease(d.m))
	}
}
