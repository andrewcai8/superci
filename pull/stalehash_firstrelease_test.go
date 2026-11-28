package main

import "testing"

// Review round 1 of #107: the first release of this code runs against versions made before descriptions, and EC2 may report
// the instance profile by name. dataDiff wanted it as an ARN, so each old version read as different: the start minted a new
// version, and every sleeper on the old one went stale, which is the turnover the PR exists to stop.
func TestTheFirstReleaseKeepsSleepersOnVersionsWithoutDescriptionsWhenEC2ReportsTheProfileByName(t *testing.T) {
	e := newRelEnv(t)
	e.api.reportsInstanceProfileByName = true
	sf1 := e.start("ami-1", relBootOld)
	tpl := e.api.byName[hibTemplateName("superci-pull", e.spec.Name, relType)]
	for i := range tpl.descs {
		tpl.descs[i] = "" // made before descriptions, as every version in EC2 is today
	}
	e.api.wrote = nil
	sf2 := e.start("ami-1", relBootOld)
	st := e.adopt(sf2, e.asleep("i-0a", "ami-1", e.version(sf1)))
	e.wantStale(st, "i-0a", false, "same data on a version made before descriptions, the profile reported by name")
	if len(e.api.wrote) != 0 {
		t.Errorf("the first release minted a version for identical data: %v", e.api.wrote)
	}
}
