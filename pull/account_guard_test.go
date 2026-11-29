package main

import "testing"

// Every script that calls AWS from a workstation acts only in ci-runners, through one check: the function against a fake aws whose sts
// answers production's account, the list of every script that calls AWS, and each entry point run under that fake: deploy/account_guard_test.py.
func TestEveryScriptThatCallsAWSChecksTheAccountFirstAndRefusesProduction(t *testing.T) {
	runScript(t, "python3", "-I", "deploy/account_guard_test.py")
}
