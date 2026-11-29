package main

import (
	"os/exec"
	"testing"
)

// alarms.sh end to end with AWS stubbed: its alarms carry no action, it makes no topic and deletes an empty one: deploy/alarms_test.sh.
func TestAlarmsHoldStateForTheGateNotifyNobodyAndDeleteOnlyAnEmptyTopic(t *testing.T) {
	cmd := exec.Command("bash", "deploy/alarms_test.sh")
	cmd.Env = append(cmd.Environ(), "AWS_ACCESS_KEY_ID=", "AWS_SECRET_ACCESS_KEY=", "AWS_SESSION_TOKEN=")
	out, err := cmd.CombinedOutput()
	t.Logf("%s", out)
	if err != nil {
		t.Fatal(err)
	}
}
