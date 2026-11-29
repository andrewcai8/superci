package main

import (
	"os/exec"
	"testing"
)

// The EC2 Instance Connect key push of ssh.sh, dev.sh and test.sh against a fake aws that fails it as AWS did on Nov 28: a
// transient failure is tried again within a bound, a permanent one is not: deploy/ic_test.sh.
func TestAKeyPushThatFailsTransientlyIsTriedAgainWithinABoundAndARefusedOneIsNot(t *testing.T) {
	cmd := exec.Command("bash", "deploy/ic_test.sh")
	cmd.Env = append(cmd.Environ(), "AWS_ACCESS_KEY_ID=", "AWS_SECRET_ACCESS_KEY=", "AWS_SESSION_TOKEN=")
	out, err := cmd.CombinedOutput()
	t.Logf("%s", out)
	if err != nil {
		t.Fatal(err)
	}
}
