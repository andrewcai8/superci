package main

import (
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// The maximum age of a hibernated machine (hibage.go): a machine asleep is ended past its own limit between 7 and 8
// hours, or on an old release, at most hibExpireCap a minute; one awake is never ended for it, and Draw never resumes
// one past its age.

const (
	pastAge  = "it slept past its maximum age"
	sleepsAt = "us-east-1"
)

var ageT0 = time.Date(2026, 11, 28, 0, 0, 0, 0, time.UTC)

// asleepAged is a machine EC2 lists stopped, born the given time before now. Its LaunchTime (Launched) is a minute ago:
// a machine started a minute ago and first launched long ago, as every one adopted after a restart may be.
func asleepAged(id string, now time.Time, age time.Duration) *Machine {
	return &Machine{ID: id, Set: "superci-4cpu", Region: sleepsAt, Type: "m8azn.xlarge", Launched: now.Add(-time.Minute), Born: now.Add(-age),
		Dispatch: true, Hib: true, RootGB: 76, State: "stopped", Lifecycle: "on-demand", Image: "ami-new", Template: "3"}
}

// agedSet is a 4cpu dispatch set with a pool of hibernated machines, listed asleep. The set launches ami-new, template 3.
func agedSet(hibernated int, now time.Time, listed ...*Machine) *DispatchSet {
	st := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 1000, Dispatch: true, Hibernated: hibernated}, nil, []string{sleepsAt}, now.Add(-time.Hour))
	st.pins = func(region, typ string) (string, string) { return "ami-new", "3" }
	st.Seen(sleepsAt, listed, now, now)
	return st
}

func whyOf(st *DispatchSet, id string) string {
	st.mu.Lock()
	defer st.mu.Unlock()
	return st.machines[id].why
}

func endedIDs(end []*Machine) []string {
	var ids []string
	for _, m := range end {
		ids = append(ids, m.ID)
	}
	slices.Sort(ids)
	return ids
}

// Each machine has a limit of its own in [7 h, 8 h), the same wherever and whenever it is computed.
func TestEachHibernatedMachineHasItsOwnLimitBetween7And8Hours(t *testing.T) {
	lo, hi := time.Duration(1<<62), time.Duration(0)
	for i := range 240 {
		id := fmt.Sprintf("i-%017x", i)
		l := hibLimit(id)
		if l < hibMinAge || l >= hibMaxAge {
			t.Fatalf("%s limit %v, want within [%v, %v)", id, l, hibMinAge, hibMaxAge)
		}
		if l != hibLimit(id) {
			t.Fatalf("%s limit is not the same twice", id)
		}
		lo, hi = min(lo, l), max(hi, l)
	}
	if hi-lo < 55*time.Minute {
		t.Fatalf("240 limits span %v, want the hour between 7 h and 8 h used (about 59 min)", hi-lo)
	}
	if hibExpireCap(240) != 8 || hibExpireCap(150) != 5 || hibExpireCap(1) != 1 || hibExpireCap(30) != 1 || hibExpireCap(31) != 2 {
		t.Fatalf("cap of 240 %d, of 150 %d: want H/30 rounded up, at least 1", hibExpireCap(240), hibExpireCap(150))
	}
}

// 1. A machine asleep past its limit is ended, with its reason, and the next tick refills it.
func TestAMachineAsleepPastItsLimitIsEndedAndTheNextTickRefillsIt(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	old, young := "i-0old", "i-0young"
	st := agedSet(2, now, asleepAged(old, now, hibLimit(old)+time.Minute), asleepAged(young, now, hibLimit(young)-time.Minute))
	if _, n := st.BackDeficit(now); n != 0 {
		t.Fatalf("a pool of 2 asleep asked for %d before any is ended", n)
	}
	st.Plan(now)
	if phaseOf(st, old) != mEnding || whyOf(st, old) != pastAge {
		t.Fatalf("the machine past its limit is %v for %q, want ending for %q", phaseOf(st, old), whyOf(st, old), pastAge)
	}
	if phaseOf(st, young) != mHibernated {
		t.Fatalf("the machine a minute inside its limit is %v, want asleep", phaseOf(st, young))
	}
	if round, n := st.BackDeficit(now); n != 1 || round == "" {
		t.Fatalf("the next tick refilled %d, want the 1 machine that was ended", n)
	}
	end, _ := st.Reconcile(now, bounds)
	if !slices.Equal(endedIDs(end), []string{old}) {
		t.Fatalf("Reconcile terminates %v, want only %s", endedIDs(end), old)
	}
	if c := st.TakeCounts(); c.ExpiredAge != 1 || c.ExpiredImage != 0 {
		t.Fatalf("counts %+v, want one ended for age", c)
	}
}

// 2. A machine awake or going to sleep is never ended for its age, however old.
func TestAMachineAwakeOrGoingToSleepIsNeverEndedForItsAge(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	st := agedSet(10, now)
	st.mu.Lock()
	for id, phase := range map[string]machinePhase{"i-0booting": mBooting, "i-0hibernating": mHibernating, "i-0resuming": mResuming, "i-0waiting": mWaiting, "i-0claimed": mClaimed} {
		m := asleepAged(id, now, 20*time.Hour)
		m.State = ""
		d := &dmachine{Machine: m, phase: phase, since: now, resumed: now, back: phase == mBooting || phase == mHibernating}
		if phase == mClaimed {
			d.session = &session{}
		}
		st.machines[id] = d
	}
	st.mu.Unlock()
	st.Plan(now)
	end, _ := st.Reconcile(now, bounds)
	for id, want := range map[string]machinePhase{"i-0booting": mBooting, "i-0hibernating": mHibernating, "i-0resuming": mResuming, "i-0waiting": mWaiting, "i-0claimed": mClaimed} {
		if got := phaseOf(st, id); got != want {
			t.Errorf("%s is %v after a tick, want %v: it was awake or going to sleep, so its age ends nothing (why %q)", id, got, want, whyOf(st, id))
		}
	}
	if len(end) != 0 {
		t.Errorf("terminated %v, want none", endedIDs(end))
	}
	if c := st.TakeCounts(); c.ExpiredAge != 0 || c.ExpiredImage != 0 {
		t.Errorf("counts %+v, want none ended for age", c)
	}
}

// 3. Draw never resumes a machine past its limit, even while the cap keeps it a minute more: it resumes the next one.
func TestDrawSkipsAMachinePastItsAgeAndResumesTheNext(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	// A pool of 3 ends 1 a minute. Both a1 and a2 are past their limits, and older than b, which Draw would take next.
	a1, a2, b := "i-0a1", "i-0a2", "i-0b"
	st := agedSet(3, now, asleepAged(a1, now, hibLimit(a1)+2*time.Hour), asleepAged(a2, now, hibLimit(a2)+time.Hour), asleepAged(b, now, hibLimit(b)-time.Hour))
	st.SetPool(2) // two are wanted, and only b is fit to resume
	resume, _, n := st.Plan(now)
	if phaseOf(st, a1) != mEnding || phaseOf(st, a2) != mHibernated {
		t.Fatalf("a1 %v a2 %v: the cap ends the most overdue one, and the other waits asleep", phaseOf(st, a1), phaseOf(st, a2))
	}
	if len(resume) != 1 || resume[0].ID != b || n != 1 {
		t.Fatalf("Plan resumed %v and asked %d cold, want only %s resumed and one cold launch for the other: a2 is past its age", endedIDs(resume), n, b)
	}
	if phaseOf(st, a2) != mHibernated {
		t.Fatalf("the machine past its age was %v, want it left asleep", phaseOf(st, a2))
	}
	st.Plan(now.Add(61 * time.Second))
	if phaseOf(st, a2) != mEnding || whyOf(st, a2) != pastAge {
		t.Fatalf("a minute on, a2 is %v for %q, want ended for its age", phaseOf(st, a2), whyOf(st, a2))
	}
}

// 4. A restart keeps a machine's age: the listing's root volume attach time says it, not the LaunchTime that moves on
// each start. A machine this process launched gets the same age.
func TestAMachineAdoptedAfterARestartKeepsItsAgeFromItsRootVolume(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	attached := now.Add(-hibLimit("i-0adopted") - time.Minute)
	listed := func(id string, launch, attach time.Time) ec2types.Instance {
		return ec2types.Instance{InstanceId: aws.String(id), InstanceType: "m8azn.xlarge", ImageId: aws.String("ami-new"), LaunchTime: aws.Time(launch),
			RootDeviceName: aws.String("/dev/xvda"), State: &ec2types.InstanceState{Name: ec2types.InstanceStateNameStopped},
			BlockDeviceMappings: []ec2types.InstanceBlockDeviceMapping{
				{DeviceName: aws.String("/dev/xvdb"), Ebs: &ec2types.EbsInstanceBlockDevice{AttachTime: aws.Time(now.Add(-time.Second))}},
				{DeviceName: aws.String("/dev/xvda"), Ebs: &ec2types.EbsInstanceBlockDevice{AttachTime: aws.Time(attach)}}},
			Tags: []ec2types.Tag{{Key: aws.String("superci-pull-set"), Value: aws.String("superci-4cpu")}, {Key: aws.String(tagMode), Value: aws.String("dispatch")},
				{Key: aws.String(tagHib), Value: aws.String("76")}, {Key: aws.String("aws:ec2launchtemplate:version"), Value: aws.String("3")}}}
	}
	// Started a minute ago (LaunchTime), first launched 8 h ago (root volume).
	adopted := listedMachine(listed("i-0adopted", now.Add(-time.Minute), attached), sleepsAt)
	if !adopted.Born.Equal(attached) || !adopted.Launched.Equal(now.Add(-time.Minute)) || !adopted.Hib || adopted.State != "stopped" {
		t.Fatalf("listed Born %v Launched %v: want the root volume's %v and the LaunchTime %v", adopted.Born, adopted.Launched, attached, now.Add(-time.Minute))
	}
	young := listedMachine(listed("i-0youngadopted", now.Add(-time.Minute), now.Add(-time.Minute)), sleepsAt)
	st := agedSet(2, now, adopted, young)
	st.Plan(now)
	if phaseOf(st, "i-0adopted") != mEnding || whyOf(st, "i-0adopted") != pastAge {
		t.Fatalf("an adopted machine launched 8 h ago but started a minute ago is %v (%q): its age is not its LaunchTime", phaseOf(st, "i-0adopted"), whyOf(st, "i-0adopted"))
	}
	if phaseOf(st, "i-0youngadopted") != mHibernated {
		t.Fatalf("an adopted machine a minute old is %v, want asleep", phaseOf(st, "i-0youngadopted"))
	}

	// A machine this process launched and one adopted from a listing, of one root attach time, have one age.
	st = agedSet(2, now)
	round, _ := st.BackDeficit(now)
	launchedAt := attached.Add(3 * time.Second) // what CreateFleet's answer said: a few seconds after the volume attached
	st.LaunchedBack(round, []*Machine{{ID: "i-0mine", Set: "superci-4cpu", Region: sleepsAt, Type: "m8azn.xlarge", Launched: launchedAt, Born: launchedAt, Image: "ami-new", Hib: true}}, launchedAt)
	st.mu.Lock()
	st.machines["i-0mine"].phase = mHibernating
	st.mu.Unlock()
	mine := listedMachine(listed("i-0mine", attached, attached), sleepsAt)
	theirs := listedMachine(listed("i-0theirs", attached, attached), sleepsAt)
	st.Seen(sleepsAt, []*Machine{mine, theirs}, now, now)
	a, b := st.machine("i-0mine"), st.machine("i-0theirs")
	if a.phase != mHibernated || b.phase != mHibernated || !a.born().Equal(attached) || !b.born().Equal(attached) {
		t.Fatalf("launched here: %v born %v; adopted: %v born %v; want both asleep, born %v", a.phase, a.born(), b.phase, b.born(), attached)
	}
}

// The birth in a listing with no root volume yet (a machine still pending) is what the process knew: the LaunchTime.
func TestAListingWithNoRootVolumeKeepsTheBirthAlreadyKnown(t *testing.T) {
	now := ageT0.Add(time.Hour)
	i := ec2types.Instance{InstanceId: aws.String("i-0p"), LaunchTime: aws.Time(now.Add(-time.Minute)), State: &ec2types.InstanceState{Name: ec2types.InstanceStateNamePending}}
	l := listedMachine(i, sleepsAt)
	if !l.Born.IsZero() {
		t.Fatalf("Born %v with no root volume, want zero so the process's own time stands", l.Born)
	}
	m := &Machine{Born: now.Add(-time.Hour), Image: "ami-x"}
	if born, image := bornImage(m, l); !born.Equal(m.Born) || image != "ami-x" {
		t.Fatalf("bornImage %v %s, want the known ones kept", born, image)
	}
	if born := (&dmachine{Machine: l}).born(); !born.Equal(l.Launched) {
		t.Fatalf("born %v, want the LaunchTime %v when nothing better is known", born, l.Launched)
	}
}

// A pool simulated minute by minute: ended machines are terminated, the refill launches what is short, and a
// replacement is asleep hibWarmMinutes after it launched.
type simPool struct {
	t         *testing.T
	st        *DispatchSet
	now       time.Time
	seq       int
	image     string
	template  string
	warming   []simWarm
	ended     map[int]int // by minute since the start
	endedIDs  []string
	minAsleep int
	minDraw   int // fresh machines asleep: those Draw would resume
	start     time.Time
	h         int
}

type simWarm struct {
	id string
	at time.Time
}

func newSimPool(t *testing.T, h int, start time.Time, listed ...*Machine) *simPool {
	p := &simPool{t: t, now: start, start: start, ended: map[int]int{}, image: "ami-new", template: "3", minAsleep: 1 << 30, minDraw: 1 << 30, h: h}
	p.st = agedSet(h, start, listed...)
	return p
}

// step advances the clock by d: one launcher tick (Plan), one Reconcile, and the refill.
func (p *simPool) step(d time.Duration) {
	p.now = p.now.Add(d)
	p.st.Plan(p.now)
	end, _ := p.st.Reconcile(p.now, bounds)
	for _, m := range end { // Reconcile names an ending machine again each minute until EC2 forgets it
		if !slices.Contains(p.endedIDs, m.ID) {
			p.endedIDs = append(p.endedIDs, m.ID)
		}
	}
	c := p.st.TakeCounts()
	p.ended[int(p.now.Sub(p.start)/time.Minute)] += c.ExpiredAge + c.ExpiredImage
	if round, n := p.st.BackDeficit(p.now); n > 0 {
		var got []*Machine
		for range n {
			p.seq++
			got = append(got, &Machine{ID: fmt.Sprintf("i-r%05d", p.seq), Set: "superci-4cpu", Region: sleepsAt, Type: "m8azn.xlarge", Launched: p.now, Born: p.now,
				Hib: true, RootGB: 76, Image: p.image, Template: p.template, Lifecycle: "on-demand"})
		}
		p.st.LaunchedBack(round, got, p.now)
		for _, m := range got {
			p.warming = append(p.warming, simWarm{m.ID, p.now.Add(hibWarmMinutes * time.Minute)})
		}
	}
	p.st.mu.Lock()
	for _, w := range p.warming {
		if m := p.st.machines[w.id]; m != nil && m.phase == mBooting && !p.now.Before(w.at) {
			m.phase = mHibernated // it asked /work, was hibernated, and a listing shows it stopped
		}
	}
	asleep, fresh := 0, 0
	for _, m := range p.st.machines {
		if m.phase == mHibernated {
			asleep++
			if p.st.sleptTooLong(m, p.now) == hibFresh {
				fresh++
			}
		}
	}
	p.st.mu.Unlock()
	p.minAsleep, p.minDraw = min(p.minAsleep, asleep), min(p.minDraw, fresh)
}

// asleepAll is n machines asleep, all born at the start, on the given image.
func asleepAll(n int, born time.Time, now time.Time, image, template string) []*Machine {
	var out []*Machine
	for i := range n {
		m := asleepAged(fmt.Sprintf("i-%017x", i), now, now.Sub(born))
		m.Image, m.Template = image, template
		out = append(out, m)
	}
	return out
}

func (p *simPool) maxEnded() (most, first, last int) {
	first, last = -1, -1
	for min, n := range p.ended {
		most = max(most, n)
		if n > 0 {
			if first < 0 || min < first {
				first = min
			}
			last = max(last, min)
		}
	}
	return most, first, last
}

// 5. 240 machines born in one second are not ended in one minute: their endings spread over the hour, no minute over
// the cap, and the pool never falls far below its size.
func TestAPoolBornInOneSecondIsEndedOverTheHourAtTheCap(t *testing.T) {
	const h = 240
	start := ageT0.Add(hibMinAge - 10*time.Minute) // the machines are 6 h 50 min old
	p := newSimPool(t, h, start, asleepAll(h, ageT0, start, "ami-new", "3")...)
	for p.now.Before(ageT0.Add(hibMaxAge + 10*time.Minute)) {
		p.step(15 * time.Second)
	}
	most, first, last := p.maxEnded()
	total := 0
	for _, n := range p.ended {
		total += n
	}
	capPerMinute := hibExpireCap(h)
	if total != h {
		t.Fatalf("%d of the %d born together were ended by 8 h 10 min", total, h)
	}
	spread := last - first
	t.Logf("240 machines born together: endings from minute %d to %d (%d min), at most %d a minute (cap %d); asleep never below %d (floor %d); fresh asleep never below %d",
		first, last, spread, most, capPerMinute, p.minAsleep, h-capPerMinute*hibWarmMinutes, p.minDraw)
	if spread < 50 {
		t.Fatalf("endings spread over %d minutes, want at least 50: one shared limit ends the pool at once", spread)
	}
	if most > capPerMinute {
		t.Fatalf("a minute ended %d, want at most the cap %d", most, capPerMinute)
	}
	if floor := h - capPerMinute*hibWarmMinutes; p.minAsleep < floor {
		t.Fatalf("the pool asleep fell to %d, want at least %d (H minus cap × the minutes a refill takes to warm)", p.minAsleep, floor)
	}
	if got := p.st.backLive(); got != h {
		t.Fatalf("the pool is %d after the refill, want %d", got, h)
	}
	if first < 10 {
		t.Fatalf("first ending at minute %d from 6 h 50 min: before 7 h", first)
	}
}

// The cap holds even when every machine is past its age at once: a pool left over from before this change, or a clock
// that jumped. The pool is ended at the cap a minute, the most overdue first, and Draw never takes one meanwhile.
func TestAPoolPastItsAgeAllAtOnceIsEndedNoFasterThanTheCap(t *testing.T) {
	const h = 240
	start := ageT0.Add(2 * hibMaxAge)
	p := newSimPool(t, h, start, asleepAll(h, ageT0, start, "ami-new", "3")...)
	snap := p.st.Snapshot(start)
	if snap.Expiring != h || snap.Asleep != h {
		t.Fatalf("snapshot expiring %d asleep %d, want all %d past their age", snap.Expiring, snap.Asleep, h)
	}
	for range 4 * 60 * 5 {
		p.step(15 * time.Second)
	}
	most, first, last := p.maxEnded()
	if capPerMinute := hibExpireCap(h); most > capPerMinute || most < capPerMinute {
		t.Fatalf("the busiest minute ended %d, want exactly the cap %d", most, capPerMinute)
	}
	if want := h / hibExpireCap(h); last-first < want-2 {
		t.Fatalf("240 past their age were ended over %d minutes, want about %d", last-first, want)
	}
	for _, id := range p.endedIDs[:h] {
		if strings.HasPrefix(id, "i-r") {
			t.Fatalf("a replacement %s was ended before the 240 old ones", id)
		}
	}
}

// 6. Machines asleep on an image other than the set's pin, or an older launch template version, are ended under the same
// cap; machines on the current ones stay. A release takes the pool over, and a machine ended is replaced from the new one.
func TestMachinesAsleepOnAnOldImageOrTemplateAreEndedUnderTheCapAndCurrentOnesStay(t *testing.T) {
	const h = 150
	now := ageT0.Add(time.Hour) // nothing is near its age
	var listed []*Machine
	old := map[string]bool{}
	for i := range h {
		m := asleepAged(fmt.Sprintf("i-%017x", i), now, 30*time.Minute)
		switch {
		case i < 90:
			m.Image = "ami-old"
			old[m.ID] = true
		case i < 120:
			m.Template = "2" // the current image, an older template version
			old[m.ID] = true
		}
		listed = append(listed, m)
	}
	p := newSimPool(t, h, now, listed...)
	if snap := p.st.Snapshot(now); snap.Expiring != 120 || snap.Asleep != h {
		t.Fatalf("snapshot expiring %d asleep %d, want 120 stale of %d", snap.Expiring, snap.Asleep, h)
	}
	for range 4 * 60 {
		p.step(15 * time.Second)
	}
	capPerMinute := hibExpireCap(h)
	most, first, last := p.maxEnded()
	if most > capPerMinute || most < capPerMinute {
		t.Fatalf("the busiest minute ended %d, want exactly the cap %d", most, capPerMinute)
	}
	if len(p.endedIDs) != len(old) {
		t.Fatalf("%d machines ended, want the %d on an old image or template", len(p.endedIDs), len(old))
	}
	for _, id := range p.endedIDs {
		if !old[id] {
			t.Fatalf("%s is on the current image and template and was ended", id)
		}
	}
	if want := 120/capPerMinute - 1; last-first < want {
		t.Fatalf("120 stale machines ended over %d minutes, want about %d at %d a minute", last-first, want, capPerMinute)
	}
	if floor := h - capPerMinute*hibWarmMinutes; p.minAsleep < floor {
		t.Fatalf("the pool asleep fell to %d, want at least %d", p.minAsleep, floor)
	}
	if snap := p.st.Snapshot(p.now); snap.Expiring != 0 || snap.Asleep != h {
		t.Fatalf("after the release the snapshot has expiring %d asleep %d, want 0 and %d: the refill is on the current image", snap.Expiring, snap.Asleep, h)
	}
	for _, id := range p.endedIDs {
		if why := whyOf(p.st, id); !strings.HasPrefix(why, "it slept on image ami-old") && !strings.HasPrefix(why, "it slept on launch template version 2") {
			t.Fatalf("%s ended for %q", id, why)
		}
	}
}

// A machine on an old release is still a working machine: Draw takes a current one first, and an old one when no current
// is asleep. A release does not empty the pool the jobs draw on.
func TestDrawResumesTheCurrentReleaseFirstAndAnOldOneWhenNoCurrentIsAsleep(t *testing.T) {
	now := ageT0.Add(time.Hour)
	oldM, fresh := asleepAged("i-0old", now, 3*time.Hour), asleepAged("i-0fresh", now, time.Hour)
	oldM.Image, oldM.Launched = "ami-old", now.Add(-3*time.Hour) // older than fresh by LaunchTime too
	st := agedSet(40, now, oldM, fresh)                          // a cap of 2 a minute ends both in the first tick unless it is spent
	st.mu.Lock()
	st.endedAt = []time.Time{now, now} // two ended this minute: the cap is spent
	st.mu.Unlock()
	st.SetPool(1)
	if resume, _, _ := st.Plan(now); len(resume) != 1 || resume[0].ID != "i-0fresh" {
		t.Fatalf("resumed %v, want the machine on the current image though the old one is older", endedIDs(resume))
	}
	st.SetPool(2)
	if resume, _, n := st.Plan(now); len(resume) != 1 || resume[0].ID != "i-0old" || n != 0 {
		t.Fatalf("resumed %v and asked %d cold, want the old-image machine when it is the only one asleep", endedIDs(resume), n)
	}
}

// 7. With hibernated 0 nothing in this change runs: no age or release is read, no machine is ended for one, and the
// snapshot and the metrics are what they were. (TestWithNoHibernatedPoolASetIsWhatItWas covers the requests.)
func TestWithNoHibernatedPoolNoMachineIsEndedForAgeAndNothingIsPublished(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	st := agedSet(0, now, asleepAged("i-0ancient", now, 40*time.Hour))
	st.pins = func(string, string) (string, string) { panic("a set that keeps no pool read its release pins") }
	st.Plan(now)
	end, _ := st.Reconcile(now, bounds)
	if !slices.Equal(endedIDs(end), []string{"i-0ancient"}) || whyOf(st, "i-0ancient") != "its set keeps no hibernated pool" {
		t.Fatalf("terminated %v for %q, want the stray ended as its pool's surplus, not for its age", endedIDs(end), whyOf(st, "i-0ancient"))
	}
	if c := st.TakeCounts(); c.ExpiredAge != 0 || c.ExpiredImage != 0 {
		t.Fatalf("counts %+v", c)
	}
	raw, _ := json.Marshal(st.Snapshot(now))
	if strings.Contains(string(raw), "expiring") {
		t.Fatalf("snapshot %s names expiring", raw)
	}
	m := Metrics{Dispatch: []DispatchSnapshot{st.Snapshot(now)}, DispatchCounts: map[string]DispatchCounts{}, StalledBy: map[string]bool{}}
	for _, d := range metricData(m, now) {
		if name := aws.ToString(d.MetricName); strings.Contains(name, "Expired") {
			t.Fatalf("a set with no hibernated pool published %s", name)
		}
	}
}

// The metrics and the snapshot of a set that keeps a pool: each minute's endings, split by reason, and the machines
// that wait for the cap.
func TestExpiredMachinesAreCountedByReasonAndTheSnapshotNamesThoseWaiting(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	a, b := "i-0a", "i-0b"
	img := asleepAged("i-0img", now, time.Hour)
	img.Image = "ami-old"
	st := agedSet(60, now, asleepAged(a, now, hibLimit(a)+time.Minute), asleepAged(b, now, hibLimit(b)+time.Minute), img, asleepAged("i-0ok", now, time.Hour)) // cap 2
	snap := st.Snapshot(now)
	if snap.Expiring != 3 || snap.Asleep != 4 {
		t.Fatalf("snapshot expiring %d asleep %d, want 3 of 4", snap.Expiring, snap.Asleep)
	}
	raw, _ := json.Marshal(snap)
	if !strings.Contains(string(raw), `"expiring":3`) {
		t.Fatalf("snapshot %s", raw)
	}
	st.Plan(now)
	if phaseOf(st, a) != mEnding || phaseOf(st, b) != mEnding || phaseOf(st, "i-0img") != mHibernated {
		t.Fatalf("a %v b %v img %v: the cap of 2 ends the two past their age before the old image", phaseOf(st, a), phaseOf(st, b), phaseOf(st, "i-0img"))
	}
	st.Plan(now.Add(time.Minute))
	c := st.TakeCounts()
	if c.ExpiredAge != 2 || c.ExpiredImage != 1 {
		t.Fatalf("counts %+v, want 2 for age and 1 for the image", c)
	}
	m := Metrics{Dispatch: []DispatchSnapshot{st.Snapshot(now.Add(time.Minute))}, DispatchCounts: map[string]DispatchCounts{"superci-4cpu": c}, StalledBy: map[string]bool{}}
	got := map[string]float64{}
	for _, d := range metricData(m, now) {
		name := aws.ToString(d.MetricName)
		if strings.HasPrefix(name, "HibernatedExpired") {
			if len(d.Dimensions) != 1 || aws.ToString(d.Dimensions[0].Name) != "Set" || aws.ToString(d.Dimensions[0].Value) != "superci-4cpu" {
				t.Fatalf("%s has dimensions %v, want Set", name, d.Dimensions)
			}
			got[name] = aws.ToFloat64(d.Value)
		}
	}
	if want := map[string]float64{"HibernatedExpired": 3, "HibernatedExpiredAge": 2, "HibernatedExpiredImage": 1}; fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("metrics %v, want %v", got, want)
	}
}

// #97's Draw once ended a sleeper past max_age_hours itself, by its LaunchTime, outside any cap. The bound on age asleep
// is one rule: expireAsleep's, with its own limit, count and cap. A machine past 8 h that the cap has not reached waits
// asleep, and Draw neither resumes it nor ends it.
func TestTheAgeBoundIsOneRuleAndDrawEndsNothing(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	a, b := "i-0a", "i-0b"
	old := func(id string, age time.Duration) *Machine {
		m := asleepAged(id, now, age)
		m.Launched = m.Born // launched by this process: its LaunchTime is its birth, so an age by LaunchTime would end it too
		return m
	}
	st := agedSet(3, now, old(a, 10*time.Hour), old(b, 10*time.Hour+time.Minute)) // cap 1
	st.Reconcile(now, bounds)                                                     // max_age_hours 8: ends one, the cap's
	st.SetPool(1)
	if resume, _, n := st.Plan(now); len(resume) != 0 || n != 1 {
		t.Fatalf("resumed %v and asked %d cold, want no resume (both are past their age) and one cold launch", endedIDs(resume), n)
	}
	ended := 0
	for _, id := range []string{a, b} {
		if phaseOf(st, id) == mEnding {
			ended++
			if why := whyOf(st, id); why != pastAge {
				t.Fatalf("%s ended for %q", id, why)
			}
		}
	}
	if ended != 1 {
		t.Fatalf("%d of two machines past 8 h ended in one minute, want only the cap's 1: Draw must not end one by its own rule", ended)
	}
	if c := st.TakeCounts(); c.ExpiredAge != 1 {
		t.Fatalf("counts %+v, want the one ending counted once", c)
	}
}

// The hibernation breaker (#97) opens on failed hibernations. A machine ended for its age or its release is not one: ten
// endings leave it closed, the pool refills them at once, and no hibernation failure is counted.
func TestAnExpiryIsNotAFailedHibernationAndNeverOpensTheBreaker(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	var listed []*Machine
	for i := range 10 {
		m := asleepAged(fmt.Sprintf("i-0e%d", i), now, 20*time.Hour)
		if i%2 == 1 {
			m.Image = "ami-old"
			m.Born = now.Add(-time.Hour)
		}
		listed = append(listed, m)
	}
	st := agedSet(240, now, listed...) // cap 8
	st.Plan(now)
	if n := st.TakeCounts(); n.ExpiredAge+n.ExpiredImage != 8 || n.ParkFailed != 0 {
		t.Fatalf("counts %+v, want 8 ended for age or release and no failed hibernation", n)
	}
	st.mu.Lock()
	fails, until := len(st.parkFails), st.breakerUntil
	st.mu.Unlock()
	if fails != 0 || !until.IsZero() || st.Snapshot(now).HibBreakerOpen {
		t.Fatalf("breaker: %d failures, open until %v: an expiry is not a failed hibernation", fails, until)
	}
	if _, n := st.BackDeficit(now); n != 240-2 {
		t.Fatalf("the refill asked %d, want 238: the pool's 240 less the 2 of the 10 still asleep, not held by a breaker", n)
	}
}

// With max_age_hours below 8 a machine resumed past it would be ended idle by Reconcile ("waited past its age"), the bug
// #97's first review found. The limit is clamped to the set's max_age_hours: a sleeper past it is expired asleep, and
// Draw never resumes it.
func TestASleeperPastAShortenedMaxAgeIsExpiredAsleepAndNeverResumed(t *testing.T) {
	now := ageT0.Add(30 * time.Hour)
	st := agedSet(3, now, asleepAged("i-0five", now, 5*time.Hour), asleepAged("i-0one", now, time.Hour))
	st.SetMaxAge(func() time.Duration { return 4 * time.Hour }) // max_age_hours: 4
	st.SetPool(2)
	resume, _, cold := st.Plan(now)
	if phaseOf(st, "i-0five") != mEnding || whyOf(st, "i-0five") != pastAge {
		t.Fatalf("the 5 h sleeper is %v (%q), want expired asleep: max_age_hours is 4", phaseOf(st, "i-0five"), whyOf(st, "i-0five"))
	}
	if len(resume) != 1 || resume[0].ID != "i-0one" || cold != 1 {
		t.Fatalf("resumed %v and asked %d cold, want only the 1 h sleeper resumed and a cold launch for the other", endedIDs(resume), cold)
	}
}

// A limit is an hour long and ends at max_age_hours when that is under 8 h (half of it under 2 h); at 8 h or more, or with
// none known, it is [7 h, 8 h) as before.
func TestAHibernatedMachinesLimitIsClampedToMaxAgeHours(t *testing.T) {
	for _, tc := range []struct {
		ceiling, lo, hi time.Duration
	}{
		{4 * time.Hour, 3 * time.Hour, 4 * time.Hour},
		{90 * time.Minute, 45 * time.Minute, 90 * time.Minute},
		{8 * time.Hour, hibMinAge, hibMaxAge},
		{20 * time.Hour, hibMinAge, hibMaxAge},
		{0, hibMinAge, hibMaxAge},
	} {
		lo, hi := time.Duration(1<<62), time.Duration(0)
		for i := range 240 {
			id := fmt.Sprintf("i-%017x", i)
			l := hibLimitWithin(id, tc.ceiling)
			if l < tc.lo || l >= tc.hi {
				t.Fatalf("ceiling %v: %s limit %v, want within [%v, %v)", tc.ceiling, id, l, tc.lo, tc.hi)
			}
			if tc.lo == hibMinAge && l != hibLimit(id) {
				t.Fatalf("ceiling %v: %s limit %v, want hibLimit's %v", tc.ceiling, id, l, hibLimit(id))
			}
			lo, hi = min(lo, l), max(hi, l)
		}
		if span := tc.hi - tc.lo; hi-lo < span*9/10 {
			t.Fatalf("ceiling %v: 240 limits span %v, want most of the %v", tc.ceiling, hi-lo, span)
		}
	}
}
