package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"testing"
	"time"
)

// rosynext is boot.sh's addition to RunsOn's ro_syn set (rosyn_test.go has the rule's swap): the Azure Front Door ranges behind
// pipelines and vstoken, and the Actions hosts' resolved addresses, so a SYN lost to them early in boot is re-rolled after 1 s
// like one lost to a listed address. Nov 29 lab: 0 of 20 us-east-1 cold boots stalled with it, 1 of 20 without; the lost SYN to
// Front Door's 13.107.42.16 was 5 of 5 stalls (5 to 25 s) without it and 5 of 5 about 1 s with it.

// The Front Door ranges, and the first GitHub contact a boot makes, in the order they must come.
var frontDoorRanges = []string{"13.107.42.0/24", "13.107.43.0/24"}

// The rendered boot data calls rosynext, in both modes, before rosyn (which is only the dispatch branch's) and before every
// place the machine can reach GitHub: the agent it fetches and runs, the runner's run.sh, the jit config's runner. It names each
// range once, so the list has one home.
func TestBootDataAddsTheFrontDoorRangesBeforeAnythingReachesGitHub(t *testing.T) {
	for _, mode := range []string{"scaleset", "dispatch"} {
		got := renderBoot(t, bootScript, mode)
		call := strings.Index(got, "\nrosynext || :\n")
		if call < 0 {
			t.Errorf("%s: the boot data does not call `rosynext || :`", mode)
			continue
		}
		for _, later := range []string{"rosyn || :", "call agent ", "call jit ", "python3 -I /run/superci-agent.py", "./run.sh"} {
			i := strings.Index(got, later)
			if i < 0 && mode == "dispatch" && later != "call jit " && later != "./run.sh" {
				t.Errorf("%s: the boot data has no %q to come after rosynext", mode, later)
			}
			if i >= 0 && i < call {
				t.Errorf("%s: %q comes before rosynext (at %d, rosynext at %d): a SYN to GitHub could be lost unprotected", mode, later, i, call)
			}
		}
		if def := strings.Index(got, "\nrosynext() {\n"); def < 0 || def > call {
			t.Errorf("%s: rosynext is not defined before it is called", mode)
		}
		for _, r := range frontDoorRanges {
			if n := strings.Count(got, r); n != 1 {
				t.Errorf("%s: %s appears %d times in the boot data, want once", mode, r, n)
			}
		}
		for _, h := range actionsHosts {
			if n := len(regexp.MustCompile(`(^|[\s(])`+regexp.QuoteMeta(h)+`([\s)]|$)`).FindAllString(got, -1)); n != 1 {
				t.Errorf("%s: %s appears %d times in the boot data, want once (one list, resolved by rosynext)", mode, h, n)
			}
		}
	}
}

type rosynextMachine struct {
	table   bool   // the image has ro_syn
	nftFail string // "", or all: every nft call fails
	hang    bool   // getent never answers, for every host
	hangOne string // a host whose lookup never answers
	failOne string // a host whose lookup fails (getent's rc 2, no answer)
	outside string // the address pipelines resolves to, in place of Front Door's 13.107.42.16
}

type rosynextRun struct {
	rc      int
	stdout  string
	set     []string // what nft add element put in the set, in order
	nft     []string // every nft call the stub saw
	getent  []string // every getent call the stub saw, sorted: the lookups run at once
	stderr  string
	wrapped []string // every command run under timeout, as "<seconds> <command>"
	elapsed time.Duration
	timeout bool // the function did not return in time
}

// runRosynext runs boot.sh's rosynext function as the rendered boot data has it, with nft and getent replaced by stubs that
// record their calls. The stub nft keeps a set: it refuses an address of GitHub's own ranges (140.82., 185.199.), as nft refuses
// an element the set's interval already holds. timeout is a shim that records what it wraps and then runs the real one; for a hang
// the seconds are scaled down so the bound shows in a short test.
func runRosynext(t *testing.T, m rosynextMachine) rosynextRun {
	t.Helper()
	got := renderBoot(t, bootScript, "dispatch")
	fn := regexp.MustCompile(`(?s)\nrosynext\(\) \{\n.*?\n\}\n`).FindString(got)
	if fn == "" {
		t.Fatal("boot.sh has no rosynext function")
	}
	realTimeout, err := exec.LookPath("timeout")
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	bin := filepath.Join(dir, "bin")
	if err := os.Mkdir(bin, 0o755); err != nil {
		t.Fatal(err)
	}
	fake := func(name, body string) {
		if err := os.WriteFile(filepath.Join(bin, name), []byte("#!/bin/bash\n"+body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	fake("nft", `echo "$*" >> "$DIR/nft"
case "$1 $2" in
  "list table") [ "$TABLE" = 1 ]; exit ;;
  "add element")
    [ "$NFT_FAIL" = all ] && exit 1
    e=$(echo "$6" | tr -d '{} ')
    case $e in 140.82.*|185.199.*) exit 1 ;; esac
    # an address inside a range the set already holds is refused, as nft refuses an overlapping element
    case $e in 13.107.42.*/*|13.107.43.*/*) ;; 13.107.42.*) ! grep -qx 13.107.42.0/24 "$DIR/set" 2> /dev/null || exit 1 ;; 13.107.43.*) ! grep -qx 13.107.43.0/24 "$DIR/set" 2> /dev/null || exit 1 ;; esac
    echo "$e" >> "$DIR/set" ;;
esac
exit 0
`)
	fake("getent", `echo "$*" >> "$DIR/getent"
[ "$HANG" = 1 ] || [ "$HANG_HOST" = "$2" ] && exec sleep 30
[ "$FAIL_HOST" = "$2" ] && exit 2
case $2 in
  broker.*) a=13.107.42.17 ;; pipelines.*) a=${PIPELINES:-13.107.42.16} ;; vstoken.*) a=13.107.42.16 ;; results-receiver.*) a=20.50.1.2 ;;
  launch.*) a=13.107.42.18 ;; pkg.*) a=13.107.42.19 ;;
  api.github.com) a=140.82.112.5 ;; codeload.github.com) a=140.82.112.6 ;; github.com) a=140.82.112.3 ;; objects.*) a=185.199.108.133 ;;
esac
printf '%s STREAM %s\n%s DGRAM\n%s RAW\n' "$a" "$2" "$a" "$a"
`)
	fake("timeout", `d=$1; shift
echo "$d $*" >> "$DIR/wrapped"
exec "$REAL_TIMEOUT" "${TSCALE:-$d}" "$@"
`)
	script := fn + "rosynext\necho rc=$?\n"
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "bash", "-c", script)
	// A function with no bound leaves its lookups sleeping: end the whole group, and do not wait on a pipe they hold.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
	cmd.WaitDelay = 2 * time.Second
	table, hang, scale := "0", "0", ""
	if m.table {
		table = "1"
	}
	if m.hang {
		hang, scale = "1", "0.2"
	}
	if m.hang || m.hangOne != "" {
		scale = "0.2"
	}
	cmd.Env = append(os.Environ(), "PATH="+bin+":"+os.Getenv("PATH"), "DIR="+dir, "TABLE="+table, "NFT_FAIL="+m.nftFail,
		"HANG="+hang, "HANG_HOST="+m.hangOne, "FAIL_HOST="+m.failOne, "PIPELINES="+m.outside, "TSCALE="+scale, "REAL_TIMEOUT="+realTimeout)
	var stderr strings.Builder
	cmd.Stderr = &stderr
	start := time.Now()
	out, err := cmd.Output()
	run := rosynextRun{elapsed: time.Since(start), stdout: string(out), stderr: stderr.String(), timeout: ctx.Err() != nil}
	if err != nil && !run.timeout {
		t.Fatalf("rosynext failed to run (%v): %s", err, out)
	}
	read := func(name string) []string {
		raw, _ := os.ReadFile(filepath.Join(dir, name))
		s := strings.TrimSpace(string(raw))
		if s == "" {
			return nil
		}
		return strings.Split(s, "\n")
	}
	run.set, run.nft, run.getent, run.wrapped = read("set"), read("nft"), read("getent"), read("wrapped")
	sort.Strings(run.getent)
	run.rc = -1
	if strings.Contains(run.stdout, "rc=0\n") {
		run.rc = 0
	} else if strings.Contains(run.stdout, "rc=") {
		run.rc = 1
	}
	return run
}

// The hosts the runner contacts first (the lab's workload: broker, pipelines, vstoken, results-receiver, api.github.com,
// codeload, github.com, objects) are all resolved, IPv4 only, and the boot data names each once.
var actionsHosts = []string{
	"broker.actions.githubusercontent.com", "pipelines.actions.githubusercontent.com", "vstoken.actions.githubusercontent.com",
	"results-receiver.actions.githubusercontent.com", "api.github.com", "codeload.github.com", "github.com", "objects.githubusercontent.com",
}

// The step puts the two Front Door ranges first, then every address the hosts resolve to that the set does not already hold,
// once each; skips what nft refuses as covered; says how many of each; and returns 0.
func TestRosynextAddsTheRangesAndTheResolvedAddresses(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: true})
	want := append(append([]string(nil), frontDoorRanges...), "20.50.1.2")
	if strings.Join(r.set, " ") != strings.Join(want, " ") {
		t.Errorf("the set holds %q, want %q (the ranges first; Front Door's /32s are inside them, GitHub's own are refused)", r.set, want)
	}
	if !strings.Contains(r.stdout, "superci-pull: rosynext added=3 skipped=8\n") {
		t.Errorf("stdout %q does not log what was added and skipped (3 and 8)", r.stdout)
	}
	if r.rc != 0 {
		t.Errorf("rosynext returned %d, want 0", r.rc)
	}
	// An address that is already in a static range is added without a word: only a move out of them is logged.
	if strings.Count(r.stdout, "outside static ranges") != 1 {
		t.Errorf("stdout %q: want one outside-the-ranges line, for 20.50.1.2", r.stdout)
	}
	for _, h := range actionsHosts {
		if !contains(r.getent, "ahostsv4 "+h) {
			t.Errorf("%s was not resolved (IPv4): %q", h, r.getent)
		}
	}
	for _, g := range r.getent {
		if !strings.HasPrefix(g, "ahostsv4 ") {
			t.Errorf("getent %q is not an IPv4 lookup", g)
		}
	}
	if r.stderr != "" {
		t.Errorf("a clean run wrote %q to stderr", r.stderr)
	}
	// An address two hosts share (pipelines and vstoken on Front Door) is added once.
	adds := 0
	for _, c := range r.nft {
		if strings.Contains(c, "{ 13.107.42.16 }") {
			adds++
		}
	}
	if adds != 1 {
		t.Errorf("13.107.42.16 was added %d times, want once: %q", adds, r.nft)
	}
	checkBounded(t, r)
}

// A resolved address outside both ranges (Front Door moved) is added to the set and logged with its host, so a move shows in the
// boot log and not as stalls.
func TestRosynextAnAddressOutsideTheRangesIsAddedAndLogged(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: true, outside: "20.60.7.9"})
	if !contains(r.set, "20.60.7.9") {
		t.Errorf("the set holds %q: pipelines' address outside the ranges was not added", r.set)
	}
	for _, w := range []string{
		"superci-pull: rosynext: pipelines.actions.githubusercontent.com 20.60.7.9 outside static ranges, added\n",
		"superci-pull: rosynext: results-receiver.actions.githubusercontent.com 20.50.1.2 outside static ranges, added\n",
	} {
		if !strings.Contains(r.stdout, w) {
			t.Errorf("stdout %q lacks %q", r.stdout, w)
		}
	}
	// GitHub's own addresses, refused as covered, are not reported as added.
	if strings.Contains(r.stdout, "140.82.112") || strings.Contains(r.stdout, "185.199") {
		t.Errorf("an address the set already held was logged as added: %q", r.stdout)
	}
	if r.rc != 0 {
		t.Errorf("rosynext returned %d, want 0", r.rc)
	}
}

// A lookup that fails (NXDOMAIN, no resolver) is logged and skipped: the other hosts and the ranges are still added, and the
// step returns 0.
func TestRosynextAFailedLookupIsLoggedAndTheBootGoesOn(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: true, failOne: "pipelines.actions.githubusercontent.com", outside: "20.60.7.9"})
	if r.rc != 0 {
		t.Errorf("rosynext returned %d with a lookup failing, want 0", r.rc)
	}
	if !strings.Contains(r.stderr, "superci-pull: rosynext: lookup of pipelines.actions.githubusercontent.com failed (rc=2), skipped\n") {
		t.Errorf("stderr %q does not say the lookup failed", r.stderr)
	}
	if contains(r.set, "20.60.7.9") {
		t.Errorf("an address of the host whose lookup failed is in the set: %q", r.set)
	}
	if !contains(r.set, "13.107.42.0/24") || !contains(r.set, "13.107.43.0/24") || !contains(r.set, "20.50.1.2") {
		t.Errorf("the set holds %q: the ranges and the other hosts' addresses must still be added", r.set)
	}
	if !strings.Contains(r.stdout, "superci-pull: rosynext added=3 skipped=") {
		t.Errorf("stdout %q", r.stdout)
	}
	checkBounded(t, r)
}

// An image without ro_syn is left alone: one read of the table, no element added, no lookup, a line saying why, and the boot goes on.
func TestRosynextOnAnImageWithoutRoSynChangesNothing(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: false})
	if len(r.set) != 0 || len(r.nft) != 1 || !strings.HasPrefix(r.nft[0], "list table ip ro_syn") {
		t.Errorf("a machine with no ro_syn: nft calls %q, set %q", r.nft, r.set)
	}
	if len(r.getent) != 0 {
		t.Errorf("hosts were resolved with no table to add to: %q", r.getent)
	}
	if !strings.Contains(r.stdout, "rosynext: no ro_syn table") || r.rc != 0 {
		t.Errorf("rc %d, stdout %q", r.rc, r.stdout)
	}
	checkBounded(t, r)
}

// nft failing every call (a RunsOn image that renamed its set) does not stop the boot: the step still tries each element, says
// it added none, and returns 0.
func TestRosynextWhenNftFailsTheBootGoesOn(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: true, nftFail: "all"})
	if r.rc != 0 {
		t.Errorf("rosynext returned %d with nft failing, want 0", r.rc)
	}
	if !strings.Contains(r.stdout, "superci-pull: rosynext added=0 skipped=11\n") {
		t.Errorf("stdout %q: want one summary, added=0 skipped=11", r.stdout)
	}
	if strings.Contains(r.stdout, "outside static ranges") {
		t.Errorf("an address nft refused was logged as added: %q", r.stdout)
	}
	adds := 0
	for _, c := range r.nft {
		if strings.HasPrefix(c, "add element ip ro_syn github_aws ") {
			adds++
		}
	}
	if adds != 11 {
		t.Errorf("%d adds were tried, want all 11 (one failure does not end the step): %q", adds, r.nft)
	}
}

// Lookups that never answer are ended by their timeout: the step returns 0 in about one timeout, still adds the ranges (which need
// no lookup), logs each lookup, and does not wait the stub's 30 s per host. Resolved in turn they would take ten of them.
func TestRosynextABoundedLookupDoesNotHoldTheBoot(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: true, hang: true})
	if r.timeout {
		t.Fatalf("rosynext did not return in 20 s with its lookups hanging: they are not bounded")
	}
	if r.elapsed > 1500*time.Millisecond {
		t.Errorf("rosynext took %v with its lookups hanging", r.elapsed)
	}
	if r.rc != 0 {
		t.Errorf("rosynext returned %d, want 0", r.rc)
	}
	if strings.Join(r.set, " ") != strings.Join(frontDoorRanges, " ") {
		t.Errorf("the set holds %q, want the two ranges alone", r.set)
	}
	if !strings.Contains(r.stdout, "superci-pull: rosynext added=2 skipped=0\n") {
		t.Errorf("stdout %q", r.stdout)
	}
	if n := strings.Count(r.stderr, "failed (rc=124), skipped"); n != len(r.getent) || n < 8 {
		t.Errorf("stderr %q: want a timed-out line for each of the %d lookups", r.stderr, len(r.getent))
	}
	checkBounded(t, r)
}

// One host that never answers costs the others nothing: its lookup times out, is logged, and the rest are added.
func TestRosynextOneHungLookupDoesNotStopTheOthers(t *testing.T) {
	r := runRosynext(t, rosynextMachine{table: true, hangOne: "vstoken.actions.githubusercontent.com"})
	if r.timeout || r.rc != 0 {
		t.Fatalf("timeout %v, rc %d", r.timeout, r.rc)
	}
	if !strings.Contains(r.stderr, "lookup of vstoken.actions.githubusercontent.com failed (rc=124), skipped\n") {
		t.Errorf("stderr %q does not name the hung lookup", r.stderr)
	}
	if !contains(r.set, "20.50.1.2") || !contains(r.set, "13.107.43.0/24") {
		t.Errorf("the set holds %q: the other hosts' addresses were not added", r.set)
	}
	checkBounded(t, r)
}

// Every nft and getent call the step made ran under `timeout N`, N at most 5: a stub's call with no wrapped twin is a call that
// could hang the boot.
func checkBounded(t *testing.T, r rosynextRun) {
	t.Helper()
	wrapped := map[string]int{}
	for _, w := range r.wrapped {
		sec, cmd, _ := strings.Cut(w, " ")
		if sec != "3" && sec != "5" {
			t.Errorf("a call is wrapped in timeout %s: %q", sec, w)
		}
		wrapped[cmd]++
	}
	for _, c := range r.nft {
		if wrapped["nft "+c] == 0 {
			t.Errorf("nft %q ran with no timeout", c)
		}
		wrapped["nft "+c]--
	}
	for _, c := range r.getent {
		if wrapped["getent "+c] == 0 {
			t.Errorf("getent %q ran with no timeout", c)
		}
		wrapped["getent "+c]--
	}
}
