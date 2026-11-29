package main

import (
	"os/exec"
	"testing"
)

// parity/probe.sh's docker checks against a fake docker, and what parity/compare.py makes of them: a working docker passes, and
// each way it can fail (no server, sudo needed, buildx, build, pull, network, service health, either round trip, cleanup) fails
// the comparison by its check's name: deploy/parity_probe_test.sh.
func TestTheParityProbeRunsDockerAsAJobDoesAndEachFailureFailsParityByName(t *testing.T) {
	out, err := exec.Command("bash", "deploy/parity_probe_test.sh").CombinedOutput()
	t.Logf("%s", out)
	if err != nil {
		t.Fatal(err)
	}
}
