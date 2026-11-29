package main

import (
	"os/exec"
	"testing"
)

// ecr-mirror.sh and ecr-sync.sh, the Docker Hub mirror's ECR and IAM step and its copy of the images ECR Public lacks, against the
// fakes in deploy/testdata/ecr: deploy/ecr_mirror_test.sh and deploy/ecr_sync_test.sh.
func TestECRMirrorAndSyncScripts(t *testing.T) {
	for _, script := range []string{"deploy/ecr_mirror_test.sh", "deploy/ecr_sync_test.sh"} {
		t.Run(script, func(t *testing.T) {
			cmd := exec.Command("bash", script)
			cmd.Env = append(cmd.Environ(), "AWS_ACCESS_KEY_ID=", "AWS_SECRET_ACCESS_KEY=", "AWS_SESSION_TOKEN=", "AWS_PROFILE=")
			out, err := cmd.CombinedOutput()
			t.Logf("%s", out)
			if err != nil {
				t.Fatal(err)
			}
		})
	}
}
