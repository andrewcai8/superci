package main

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// Nov 28: #105, a config-only release, moved the hibernated templates from version 2 to 3 with the same data in both, and
// every sleeper went stale (88 of superci-8cpu, 166 of superci-4cpu). These tests start the listener the way a release does
// (ensureHibTemplates against a fake EC2 that keeps each version's data), list the sleepers a restarted listener adopts, and ask
// whether each is stale. They use only what main has, so each fails at an assertion on 5ef571c.

const (
	relType    = "m8a.2xlarge"
	relBootOld = testBoot
)

// relEnv is a hibernated pool across releases: one fake EC2, and one set of the superci-8cpu size with a single type.
type relEnv struct {
	t     *testing.T
	api   *recordingTemplates
	spec  SetSpec
	types instanceTypes
	now   time.Time
}

func newRelEnv(t *testing.T) *relEnv {
	t.Helper()
	c, err := LoadConfig("")
	if err != nil {
		t.Fatal(err)
	}
	spec := c.Sets()[slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == "superci-8cpu" })]
	spec.Types, spec.HibernatedTypes, spec.Dispatch, spec.Hibernated = []string{relType}, nil, true, 120
	return &relEnv{t: t, spec: spec, now: ageT0.Add(2 * time.Hour), types: instanceTypes{relType: {32768, true}},
		api: &recordingTemplates{templates: &templates{byName: map[string]*fakeTemplate{}}, data: map[string]*ec2types.RequestLaunchTemplateData{}}}
}

// start is a listener's start with the given image and boot script: it ensures the hibernated template and returns the set's fleet.
func (e *relEnv) start(image, boot string) *SetFleet {
	e.t.Helper()
	r := &Region{Name: sleepsAt, image: image, root: "/dev/sda1"}
	subnets := map[string]string{"us-east-1a": "subnet-a"}
	offers := []ec2types.InstanceTypeOffering{{InstanceType: relType, Location: aws.String("us-east-1a")}}
	sr := &setRegion{pools: rankedPools(offers, subnets, e.spec.Types)}
	tags := []ec2types.Tag{{Key: aws.String("purpose"), Value: aws.String("superci-pull")}}
	if err := sr.ensureHibTemplates(context.Background(), e.api, e.types, rootImage(30), r, "superci-pull", boot, "sg-1", e.spec, tags); err != nil {
		e.t.Fatal(err)
	}
	return &SetFleet{fleet: &Fleet{regions: []*Region{r}}, spec: e.spec, regions: map[string]*setRegion{sleepsAt: sr}}
}

// version is the launch template version the set launches its hibernated machines from.
func (e *relEnv) version(sf *SetFleet) string { return sf.regions[sleepsAt].hib[relType].version }

// asleep is a sleeper that booted from the given image and template version.
func (e *relEnv) asleep(id, image, version string) *Machine {
	m := asleepAged(id, e.now, 30*time.Minute)
	m.Set, m.Type, m.Image, m.Template = e.spec.Name, relType, image, version
	return m
}

// adopt is a restarted listener: a new set of the fleet's, which lists the sleepers EC2 shows.
func (e *relEnv) adopt(sf *SetFleet, listed ...*Machine) *DispatchSet {
	st := NewDispatchSet(sf.spec, sf, []string{sleepsAt}, e.now.Add(-time.Hour))
	st.Seen(sleepsAt, listed, e.now, e.now)
	return st
}

// stale says whether the listener would end a sleeper for its release.
func staleIn(st *DispatchSet, id string, now time.Time) bool {
	st.mu.Lock()
	defer st.mu.Unlock()
	return st.sleptTooLong(st.machines[id], now) == hibStale
}

func (e *relEnv) wantStale(st *DispatchSet, id string, want bool, why string) {
	e.t.Helper()
	if got := staleIn(st, id, e.now); got != want {
		e.t.Errorf("%s: stale %v, want %v: %s (staleRelease %q)", id, got, want, why, st.staleRelease(st.machine(id)))
	}
}

// A config-only release changes nothing a sleeper boots, so it keeps every sleeper. The release's start makes a new template
// version number anyway when EC2 reports the stored data in a shape the start's comparison does not read as the same, and
// another writer's version for the same data does the same: the sleepers' staleness is a question of what they boot.
func TestAConfigOnlyReleaseKeepsTheSleepersWhateverVersionNumberItMakes(t *testing.T) {
	t.Run("a start that finds its data already there reuses the version", func(t *testing.T) {
		e := newRelEnv(t)
		sf1 := e.start("ami-1", relBootOld)
		if e.version(sf1) != "1" {
			t.Fatalf("first start launches version %s, want 1", e.version(sf1))
		}
		e.api.wrote = nil
		sf2 := e.start("ami-1", relBootOld) // the config-only release's restart
		if len(e.api.wrote) != 0 || e.version(sf2) != "1" {
			t.Fatalf("a restart with the same data wrote %v and launches version %s, want nothing written and version 1", e.api.wrote, e.version(sf2))
		}
		st := e.adopt(sf2, e.asleep("i-0a", "ami-1", "1"))
		e.wantStale(st, "i-0a", false, "the same image and data")
	})
	t.Run("EC2 reports the stored data in another shape, and a version is made anyway", func(t *testing.T) {
		e := newRelEnv(t)
		e.api.reportsInstanceProfileByName = true // what the first start stored: the profile by name, no ARN
		sf1 := e.start("ami-1", relBootOld)
		e.api.wrote = nil
		sf2 := e.start("ami-1", relBootOld)
		if len(e.api.wrote) != 0 {
			t.Errorf("a restart with the same data wrote %v: EC2's shape of the stored data made a version for data the template holds", e.api.wrote)
		}
		st := e.adopt(sf2, e.asleep("i-0a", "ami-1", e.version(sf1)), e.asleep("i-0b", "ami-1", e.version(sf2)))
		e.wantStale(st, "i-0a", false, "it booted the data the set launches now, from the version the first start made")
		e.wantStale(st, "i-0b", false, "it booted the data the set launches now")
	})
	t.Run("another writer makes a version for the same data", func(t *testing.T) {
		e := newRelEnv(t)
		sf1 := e.start("ami-1", relBootOld)
		tpl := e.api.byName[hibTemplateName("superci-pull", e.spec.Name, relType)]
		// A version made by a listener of another build, or by hand: the same data, no description, and a number above.
		tpl.versions = append(tpl.versions, tpl.versions[0])
		tpl.descs = append(tpl.descs, "")
		sf2 := e.start("ami-1", relBootOld)
		st := e.adopt(sf2, e.asleep("i-0a", "ami-1", "1"), e.asleep("i-0b", "ami-1", "2"))
		e.wantStale(st, "i-0a", false, "version 1 boots what version 2 does ("+e.version(sf1)+" then "+e.version(sf2)+")")
		e.wantStale(st, "i-0b", false, "version 2 boots the same")
	})
}

// A new image changes what every sleeper boots: they expire. A release that goes back to the image of an older version boots
// that version's data again, so the sleepers that still sleep on it are current and those of the image it left are not.
func TestAnImageChangeExpiresTheSleepersAndOnlyThose(t *testing.T) {
	e := newRelEnv(t)
	sf1 := e.start("ami-1", relBootOld)
	sf2 := e.start("ami-2", relBootOld) // the pin moves
	if e.version(sf1) == e.version(sf2) {
		t.Fatalf("a new image launches version %s again", e.version(sf2))
	}
	// A sleeper's image is read from its own listing; a machine whose listing named none is judged by the data of its version.
	st := e.adopt(sf2, e.asleep("i-0old", "ami-1", e.version(sf1)), e.asleep("i-0new", "ami-2", e.version(sf2)), e.asleep("i-0blind", "", e.version(sf1)))
	e.wantStale(st, "i-0old", true, "it slept on the old image")
	e.wantStale(st, "i-0new", false, "it slept on the image the set launches")
	e.wantStale(st, "i-0blind", true, "its version booted the old image's data")
	// The pin goes back (a rollback): the older version holds that data and is the one launched, and a sleeper on the newer is the stale one.
	e.api.wrote = nil
	sf3 := e.start("ami-1", relBootOld)
	if slices.ContainsFunc(e.api.wrote, func(w string) bool { return strings.HasPrefix(w, "version") }) || e.version(sf3) != e.version(sf1) {
		t.Errorf("a rollback to an image a version holds wrote %v and launches version %s, want version %s reused (only its default moves)", e.api.wrote, e.version(sf3), e.version(sf1))
	}
	st = e.adopt(sf3, e.asleep("i-0a", "ami-1", e.version(sf1)), e.asleep("i-0b", "ami-2", e.version(sf2)), e.asleep("i-0c", "", e.version(sf2)))
	e.wantStale(st, "i-0a", false, "it booted the image the set launches again")
	e.wantStale(st, "i-0b", true, "it slept on the image the rollback left")
	e.wantStale(st, "i-0c", true, "its version booted the image the rollback left")
}

// A boot script changed by one byte changes what a sleeper boots (the agent, boot.sh, the pins): the sleepers of the old script
// expire. A release that goes back to a script a version holds makes the sleepers of that version current again.
func TestAUserDataChangeExpiresTheSleepersAndOnlyThose(t *testing.T) {
	e := newRelEnv(t)
	sf1 := e.start("ami-1", relBootOld)
	sf2 := e.start("ami-1", relBootOld+"echo a pin moved\n")
	if e.version(sf1) == e.version(sf2) {
		t.Fatalf("a changed script launches version %s again", e.version(sf2))
	}
	st := e.adopt(sf2, e.asleep("i-0old", "ami-1", e.version(sf1)), e.asleep("i-0new", "ami-1", e.version(sf2)))
	e.wantStale(st, "i-0old", true, "its version's user data is the old script")
	e.wantStale(st, "i-0new", false, "its version's user data is the script the set launches")
	sf3 := e.start("ami-1", relBootOld)
	st = e.adopt(sf3, e.asleep("i-0a", "ami-1", e.version(sf1)), e.asleep("i-0b", "ami-1", e.version(sf2)))
	e.wantStale(st, "i-0a", false, "the script is back")
	e.wantStale(st, "i-0b", true, "its script is the one the rollback left")
}

// A restarted listener adopts the sleepers it lists and classifies them from EC2's own tag of the version each booted from, with
// no memory of the last process: a sleeper of a version outside what the start read is not stale (age still ends it).
func TestARestartedListenerClassifiesWhatItAdoptsAndLeavesAnUnknownVersionAlone(t *testing.T) {
	e := newRelEnv(t)
	sf1 := e.start("ami-1", relBootOld)
	sf2 := e.start("ami-1", relBootOld+"echo changed\n")
	st := e.adopt(sf2, e.asleep("i-0a", "ami-1", e.version(sf1)), e.asleep("i-0b", "ami-1", e.version(sf2)), e.asleep("i-0x", "ami-1", "41"), e.asleep("i-0y", "ami-1", ""))
	e.wantStale(st, "i-0a", true, "version 1 boots the old script")
	e.wantStale(st, "i-0b", false, "the version the set launches")
	e.wantStale(st, "i-0x", false, "a version the start did not read is unknown, and unknown is not stale")
	e.wantStale(st, "i-0y", false, "a sleeper with no version is not stale")
}

// #106 (type-m8a-trial) marks a sleeper of a type the set no longer launches stale, at the top of staleRelease; this change replaces
// the version-number rule below it. They are independent clauses of one function, and a type the set no longer launches has no
// template to hash, so the two never decide the same machine:
//   - a sleeper of a type the set still launches is stale for its image or its data, with or without the type rule;
//   - a sleeper of a dropped type has no data to compare (pins names no version for it), so this change alone leaves it alone, and
//     with #106 it is stale by the type rule, whatever data it booted, and drains through the same room and cap.
//
// Whether the type rule is present is read off staleRelease itself, so this test holds before and after #106 lands: a dropped
// type's sleeper is either not stale (this change alone) or stale for the type rule's reason and then it drains.
func TestTheHashRuleAndAnyTypeRuleComposeInStaleRelease(t *testing.T) {
	e := newRelEnv(t)
	e.spec.Hibernated = 5
	sf1 := e.start("ami-1", relBootOld)
	e.start("ami-1", relBootOld+"echo changed\n") // version 2
	// A version for the same data as version 2 made by another writer: the set launches version 3 now, and version 2 boots the same.
	tpl := e.api.byName[hibTemplateName("superci-pull", e.spec.Name, relType)]
	tpl.versions, tpl.descs = append(tpl.versions, tpl.versions[1]), append(tpl.descs, "")
	sf2 := e.start("ami-1", relBootOld+"echo changed\n")
	cur := e.asleep("i-0cur", "ami-1", e.version(sf2))
	same := e.asleep("i-0same", "ami-1", "2")
	old := e.asleep("i-0old", "ami-1", e.version(sf1))
	dropCur := e.asleep("i-0dc", "ami-1", e.version(sf2)) // a type the set no longer launches (m8azn.3xlarge left it)
	dropCur.Type = "m8azn.3xlarge"
	dropOld := e.asleep("i-0do", "ami-1", e.version(sf1))
	dropOld.Type = "m8azn.3xlarge"
	st := e.adopt(sf2, cur, same, old, dropCur, dropOld)

	e.wantStale(st, "i-0cur", false, "a type the set launches, on its data")
	e.wantStale(st, "i-0same", false, "an older version number that boots the same data")
	e.wantStale(st, "i-0old", true, "a type the set launches, on data it no longer boots (the hash rule)")
	typeRule := false
	for _, id := range []string{"i-0dc", "i-0do"} {
		switch why := st.staleRelease(st.machine(id)); {
		case why == "": // this change alone: there is no template of that type to compare it with
			if typeRule {
				t.Errorf("%s: not stale, though the other machine of the dropped type is stale for the type rule", id)
			}
		case strings.Contains(why, "no longer one of the set's"): // with #106
			typeRule = true
			e.wantStale(st, id, true, "#106's type rule")
		default:
			t.Errorf("%s: a dropped type's sleeper is stale for %q: only the type rule may say so", id, why)
		}
	}
	t.Logf("the type rule is present: %v", typeRule)
	// Both rules drain through the one expireAsleep room and cap: the stale ones end, and the current one never does.
	st.mu.Lock()
	for tick := range 6 {
		st.expireAsleep(e.now.Add(time.Duration(tick) * time.Minute))
	}
	st.mu.Unlock()
	if phaseOf(st, "i-0cur") == mEnding || phaseOf(st, "i-0same") == mEnding {
		t.Error("a sleeper on the current type and data was ended for its release")
	}
	if phaseOf(st, "i-0old") != mEnding {
		t.Errorf("the sleeper on old data was not ended: phase %v", phaseOf(st, "i-0old"))
	}
	if typeRule && (phaseOf(st, "i-0dc") != mEnding || phaseOf(st, "i-0do") != mEnding) {
		t.Errorf("with the type rule, the sleepers of the dropped type are in phases %v and %v, want both ended", phaseOf(st, "i-0dc"), phaseOf(st, "i-0do"))
	}
}

// A start makes a version only for data no recent version holds: identical data reuses the version (and makes it the default
// again when something moved it), and changed data makes a new one.
func TestIdenticalDataReusesTheVersionAndChangedDataMakesANewOne(t *testing.T) {
	api := &templates{byName: map[string]*fakeTemplate{}}
	v1 := ensure(t, api, "#!/bin/sh\nv1")
	v2 := ensure(t, api, "#!/bin/sh\nv2")
	if v1.version != "1" || v2.version != "2" {
		t.Fatalf("versions %s and %s, want 1 and 2 for two scripts", v1.version, v2.version)
	}
	api.wrote = nil
	again := ensure(t, api, "#!/bin/sh\nv2")
	if again.version != "2" || len(api.wrote) != 0 {
		t.Fatalf("the same data: version %s, wrote %v, want version 2 and nothing", again.version, api.wrote)
	}
	// The script the template held before v2: version 1 holds it, so it is the version launched, not a third copy of it.
	back := ensure(t, api, "#!/bin/sh\nv1")
	tpl := api.byName["superci-pull-superci-4cpu"]
	if back.version != "1" || len(tpl.versions) != 2 {
		t.Fatalf("data an older version holds: launches version %s of %d, want version 1 reused and no third version (wrote %v)", back.version, len(tpl.versions), api.wrote)
	}
	if tpl.def != 1 {
		t.Fatalf("$Default is version %d, want 1: the version the fleet launches", tpl.def)
	}
	if third := ensure(t, api, "#!/bin/sh\nv3"); third.version != "3" || len(tpl.versions) != 3 {
		t.Fatalf("changed data: version %s of %d, want a third version", third.version, len(tpl.versions))
	}
}

// What a version holds is read from EC2, and a read that fails is not "nothing held": it was (the error was dropped into the branch
// that makes a version), so a throttled or timed-out start made a version for data already there.
func TestAFailedReadOfTheVersionsMakesNoVersion(t *testing.T) {
	api := &templates{byName: map[string]*fakeTemplate{}}
	ensure(t, api, "#!/bin/sh\nv1")
	tpl := api.byName["superci-pull-superci-4cpu"]
	tpl.failDescribe = errors.New("RequestLimitExceeded: Request limit exceeded.")
	api.wrote = nil
	sr := &setRegion{}
	r := &Region{Name: "us-east-1", image: pinID, root: "/dev/sda1"}
	err := sr.ensureTemplate(context.Background(), api, r, "superci-pull-superci-4cpu", "#!/bin/sh\nv1", "sg-1", 60, templateSpec(t), nil)
	if err == nil || len(api.wrote) != 0 || len(tpl.versions) != 1 {
		t.Fatalf("a start whose read of the versions failed: err %v, wrote %v, %d versions; want the error, no write, 1 version", err, api.wrote, len(tpl.versions))
	}
}

// EC2 answers a name no template has with an error, not an empty list: that is a template to make, and the first version is its default.
func TestATemplateEC2SaysIsNotThereIsMade(t *testing.T) {
	api := &templates{byName: map[string]*fakeTemplate{}, missingIsAnError: true}
	sr := ensure(t, api, "#!/bin/sh\nv1")
	if sr.version != "1" || api.byName["superci-pull-superci-4cpu"] == nil || api.byName["superci-pull-superci-4cpu"].def != 1 {
		t.Fatalf("a template EC2 does not have: version %s, wrote %v", sr.version, api.wrote)
	}
}

// Cause (fleet.go ensureData on 5ef571c): the start compares only $Latest, field by field, with what EC2 reports back, and makes a
// version for any difference it finds there. An instance profile EC2 reports by name, without the ARN the comparison reads, is one:
// each start then makes a version for data the template holds, and each version number ends the sleepers of the one before.
func TestEachStartMakesNoVersionForDataEC2ReportsInAnotherShape(t *testing.T) {
	api := &templates{byName: map[string]*fakeTemplate{}, reportsInstanceProfileByName: true}
	ensure(t, api, "#!/bin/sh\nv1")
	for i := range 3 {
		ensure(t, api, "#!/bin/sh\nv1")
		if n := len(api.byName["superci-pull-superci-4cpu"].versions); n != 1 {
			t.Fatalf("restart %d of the same data left %d versions of the template: %s", i+1, n, fmt.Sprint(api.wrote))
		}
	}
}
