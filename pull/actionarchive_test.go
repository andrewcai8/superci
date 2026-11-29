package main

import (
	"os/exec"
	"testing"
)

func runScript(t *testing.T, name string, args ...string) {
	t.Helper()
	cmd := exec.Command(name, args...)
	cmd.Env = append(cmd.Environ(), "AWS_ACCESS_KEY_ID=", "AWS_SECRET_ACCESS_KEY=", "AWS_SESSION_TOKEN=")
	out, err := cmd.CombinedOutput()
	t.Logf("%s", out)
	if err != nil {
		t.Fatal(err)
	}
}

// The generator reads a repository's workflows and composite actions and lists every remote action pin, nested composites
// included, and the drift check names a pin the checked-in list lacks: tools/actionarchive/test_actionarchive.py.
func TestTheActionArchiveGeneratorFindsEveryRemotePinAndTheDriftCheckNamesWhatTheListLacks(t *testing.T) {
	runScript(t, "python3", "-I", "tools/actionarchive/test_actionarchive.py")
}

// image-actions.sh lays the archives out as the runner reads them and stops the build on a missing or bad one:
// deploy/image-actions_test.sh.
func TestTheImageActionsStepLaysOutTheCacheAsTheRunnerReadsIt(t *testing.T) {
	runScript(t, "bash", "deploy/image-actions_test.sh")
}

// actions-drift.sh warns at a release and fails the image build when the list lacks a pin: deploy/actions-drift_test.sh.
func TestTheActionsDriftCheckWarnsAtAReleaseAndFailsTheImageBuild(t *testing.T) {
	runScript(t, "bash", "deploy/actions-drift_test.sh")
}
