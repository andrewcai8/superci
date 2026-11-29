package main

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// machineUp runs deploy/machine-up.sh as boot.sh does, with /usr/local/bin and /etc/docker moved under a temporary
// directory and fakes for the metadata service, S3, systemd and the registry's answer. The daemon the fake S3 serves is a
// script that runs this test binary as pullcache for docker-mirror (so the real daemon.json edit runs) and logs the rest.
// up says whether the mirror answers /v2/, active whether dockerd is running.
func machineUp(t *testing.T, daemonJSON string, up, active bool) (dir, log string) {
	t.Helper()
	d := t.TempDir()
	for _, sub := range []string{"bin", "fake", "etc/docker", "externals"} {
		os.MkdirAll(filepath.Join(d, sub), 0o755)
	}
	if daemonJSON != "" {
		os.WriteFile(filepath.Join(d, "etc/docker/daemon.json"), []byte(daemonJSON), 0o644)
	}
	src, err := os.ReadFile("deploy/machine-up.sh")
	if err != nil {
		t.Fatal(err)
	}
	script := strings.NewReplacer("/usr/local/bin/", d+"/bin/", "/etc/docker/", d+"/etc/docker/").Replace(string(src))
	os.WriteFile(filepath.Join(d, "machine-up.sh"), []byte(script), 0o755)
	daemon := "#!/bin/bash\necho \"pullcache $*\" >> " + d + "/log\n[ \"$1\" = docker-mirror ] && exec env PULLCACHE_TEST_MAIN=1 " + os.Args[0] + " \"$@\"\nexit 0\n"
	os.WriteFile(filepath.Join(d, "daemon"), []byte(daemon), 0o755)
	fakes := map[string]string{
		"curl":        `case "$*" in *api/token*) echo tok ;; *placement/region*) echo us-east-2 ;; *127.0.0.1:8258/v2/*) echo "curl mirror" >> $D/log; [ "$UP" = 1 ] ;; *) exit 7 ;; esac`,
		"aws":         `case "$*" in *bin/pullcache-linux-*) cp $D/daemon "${@: -1}" ;; *bin/RELEASE.json*) echo "{\"bin/pullcache-linux-$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')\":\"$(sha256sum < $D/daemon | cut -d' ' -f1)\"}" ;; *) exit 1 ;; esac`,
		"systemd-run": `echo "systemd-run $*" >> $D/log; case "$*" in *--unit=pullcache\ *) printf http://10.0.0.5:8257 > $D/externals/pullcache.address ;; esac`,
		"systemctl":   `echo "systemctl $*" >> $D/log; case "$*" in *is-active*) [ "$ACTIVE" = 1 ] ;; esac`,
	}
	for name, body := range fakes {
		os.WriteFile(filepath.Join(d, "fake", name), []byte("#!/bin/bash\n"+body+"\n"), 0o755)
	}
	cmd := exec.Command("bash", filepath.Join(d, "machine-up.sh"))
	b := func(v bool) string {
		if v {
			return "1"
		}
		return "0"
	}
	cmd.Env = append(os.Environ(), "PATH="+d+"/fake:"+os.Getenv("PATH"), "D="+d, "UP="+b(up), "ACTIVE="+b(active),
		"PULLCACHE_BUCKET=superci-pull-cache-243891825325-us-east-2", "PULLCACHE_EXTERNALS="+d+"/externals")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("machine-up.sh: %v\n%s", err, out)
	}
	l, _ := os.ReadFile(filepath.Join(d, "log"))
	return d, string(l)
}

func TestMachineUpPointsDockerAtTheMirrorOnlyOnceItAnswers(t *testing.T) {
	d, log := machineUp(t, `{"log-driver":"json-file"}`, true, false)
	if !strings.Contains(log, "--unit=pullcache-registry") || !strings.Contains(log, "--setenv=PULLCACHE_REGION=us-east-2") || !strings.Contains(log, "pullcache registry") {
		t.Errorf("the registry unit is not started in the machine's region:\n%s", log)
	}
	var conf map[string]any
	raw, _ := os.ReadFile(filepath.Join(d, "etc/docker/daemon.json"))
	if err := json.Unmarshal(raw, &conf); err != nil || conf["log-driver"] != "json-file" || conf["registry-mirrors"].([]any)[0] != "http://127.0.0.1:8258" {
		t.Errorf("daemon.json = %s (%v)", raw, err)
	}
	if strings.Contains(log, "reload") {
		t.Errorf("a dockerd that is not running was reloaded:\n%s", log)
	}
	if !strings.Contains(log, "--unit=pullcache ") || !strings.Contains(log, "pullcache wrap") {
		t.Errorf("the cache is not started as before:\n%s", log)
	}

	_, log = machineUp(t, "", true, true)
	if !strings.Contains(log, "systemctl reload docker.service") {
		t.Errorf("a running dockerd is not reloaded:\n%s", log)
	}
	_, log = machineUp(t, `{"registry-mirrors":["http://127.0.0.1:8258"]}`, true, true)
	if strings.Contains(log, "reload") {
		t.Errorf("dockerd reloaded for a daemon.json that already said so:\n%s", log)
	}
}

func TestMachineUpLeavesDockerAloneWhenTheMirrorDoesNotAnswer(t *testing.T) {
	d, log := machineUp(t, `{"log-driver":"json-file"}`, false, true)
	if raw, _ := os.ReadFile(filepath.Join(d, "etc/docker/daemon.json")); string(raw) != `{"log-driver":"json-file"}` {
		t.Errorf("daemon.json changed with no mirror answering: %s", raw)
	}
	if strings.Contains(log, "docker-mirror") || strings.Contains(log, "reload") || strings.Count(log, "curl mirror") != 40 {
		t.Errorf("want 40 tries (2 s at most) and no docker change:\n%s", log)
	}
	if !strings.Contains(log, "--unit=pullcache ") || !strings.Contains(log, "pullcache wrap") {
		t.Errorf("the cache is not started when the mirror is down:\n%s", log)
	}
}
