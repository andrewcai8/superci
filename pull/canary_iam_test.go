package main

import (
	"os/exec"
	"testing"
)

// canary-iam.sh, the canary's narrow IAM and launch template step, against the fake aws: deploy/canary_iam_test.sh.
func TestCanaryIAMPutsOnlyTheCanarysPolicyAndUserData(t *testing.T) {
	cmd := exec.Command("bash", "deploy/canary_iam_test.sh")
	cmd.Env = append(cmd.Environ(), "AWS_ACCESS_KEY_ID=", "AWS_SECRET_ACCESS_KEY=", "AWS_SESSION_TOKEN=")
	out, err := cmd.CombinedOutput()
	t.Logf("%s", out)
	if err != nil {
		t.Fatal(err)
	}
}
