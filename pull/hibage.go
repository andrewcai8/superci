package main

import (
	"cmp"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// A hibernated machine holds what it had when it was hydrated: the checkout, the dependency caches and the pins of that
// hour, and the agent and boot.sh of the release that launched it. The longer it sleeps, the more a job on it must fetch
// again, and the longer an old agent serves after a release. So a machine asleep has a maximum age (hibMaxAge, 8 h), and
// one asleep on an old release (an image, or a launch template version, the set no longer launches) is ended the same
// way. An ended machine is refilled by BackDeficit as any pool machine is.
//
// Only a machine asleep (mHibernated) is ended for this. One awake (booting, resuming, waiting, running a job) or going to
// sleep is not: its age is a reason to end it nowhere else, and a job holds it until it is over.

const (
	// hibMinAge and hibMaxAge bound a machine's limit: each has its own, between them (hibLimit). The pool fills all at once
	// when it is turned on (240 machines in a burst for superci-4cpu), so one shared limit would end and refill every
	// machine in one tick and leave the pool near empty while the refill boots. Spread over this hour, the endings come
	// at about H/60 a minute.
	hibMinAge = 7 * time.Hour
	hibMaxAge = 8 * time.Hour
	// hibWarmMinutes is how long a replacement takes to be asleep: a CreateFleet (seconds), boot and hydration (47 s in the
	// lab), the hibernation (7 to 36 s) and the listing that shows it stopped. Two minutes is past all of them.
	hibWarmMinutes = 2
)

// hibLimit is the age at which a machine asleep is too old: from a hash of its instance id, in [hibMinAge, hibMaxAge). The
// same id has the same limit in every process and after a restart, and ids launched in one second do not share one.
func hibLimit(id string) time.Duration { return hibLimitWithin(id, hibMaxAge) }

// hibLimitWithin is hibLimit under a ceiling, the listener's max_age_hours: the same hour (or half of a ceiling under 2 h)
// of limits, moved down to end at the ceiling when it is below hibMaxAge. A machine resumed past max_age_hours is ended
// idle by Reconcile ("waited past its age"), so no machine may sleep past it. A ceiling of 8 h or more, or none (0), is
// hibLimit's [7 h, 8 h).
func hibLimitWithin(id string, ceiling time.Duration) time.Duration {
	top := hibMaxAge
	if ceiling > 0 {
		top = min(top, ceiling)
	}
	span := min(hibMaxAge-hibMinAge, top/2)
	if span <= 0 {
		return top
	}
	sum := sha256.Sum256([]byte("superci-pull-hib-age/" + id))
	return top - span + time.Duration(binary.BigEndian.Uint64(sum[:8])%uint64(span))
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
	hibStale            // on an image or launch template version the set no longer launches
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
// whose image or version is unknown is not.
func (st *DispatchSet) staleRelease(m *dmachine) string {
	if st.pins == nil {
		return ""
	}
	image, version := st.pins(m.Region, m.Type)
	if image != "" && m.Image != "" && m.Image != image {
		return fmt.Sprintf("it slept on image %s, and the set now launches %s", m.Image, image)
	}
	have, err1 := strconv.Atoi(m.Template)
	want, err2 := strconv.Atoi(version)
	if err1 == nil && err2 == nil && have < want {
		return fmt.Sprintf("it slept on launch template version %d, and the set now launches %d", have, want)
	}
	return ""
}

// drawOrder is the order Draw resumes machines in: one on the release the set launches now before an old one, then the
// oldest first. A machine on an old release is still a working machine, as every machine of the set was before the
// release, so it serves a job when no fresh one is asleep; the cap ends it soon enough, and ordering it last keeps a
// release from emptying the pool the jobs draw on.
func drawOrder(st *DispatchSet, now time.Time) func(a, b *dmachine) int {
	return func(a, b *dmachine) int {
		if x, y := st.sleptTooLong(a, now), st.sleptTooLong(b, now); x != y {
			return int(x) - int(y)
		}
		if c := a.born().Compare(b.born()); c != 0 {
			return c
		}
		return strings.Compare(a.ID, b.ID)
	}
}

// expireAsleep ends the machines asleep that are past their age or on an old release, at most hibExpireCap in any minute
// of this set: the most overdue first, those past their age before those on an old release. The rest wait for the next
// tick, asleep, and Draw leaves a past-age one alone meanwhile. The caller holds the lock.
func (st *DispatchSet) expireAsleep(now time.Time) {
	if !st.ready() {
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
	room := min(max(0, hibExpireCap(st.hibernated)-len(st.endedAt)), len(over))
	slices.SortFunc(over, func(a, b due) int {
		return cmp.Or(cmp.Compare(b.state, a.state), cmp.Compare(b.over, a.over), strings.Compare(a.m.ID, b.m.ID))
	})
	for _, d := range over[:room] {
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
