package main

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// RunsOn's ro_syn rule as the image ships it (runner-images-for-aws, configure-syn-reroll.sh), and the rule boot.sh
// writes in its place: the same match, the same ct timeout, snat to the machine's address for the masquerade.
const (
	roSynMasq = `meta oiftype ether tcp dport 443 ip daddr @github_aws counter ct timeout set "syn1s" masquerade fully-random`
	roSynSnat = `meta oiftype ether tcp dport 443 ip daddr @github_aws counter ct timeout set syn1s snat to 172.31.13.71 fully-random`
)

// rosynRun is what a run of boot.sh's tail did on a machine with fake nft, ip, systemctl and curl: the calls they were
// asked (with the stdin nft was given), the chain nft ends with, what the script wrote to stderr, and the script's own calls
// (call, mark, python3, poweroff).
type rosynRun struct {
	calls  []string
	chain  string
	stderr string
	boot   []string
}

type rosynMachine struct {
	mode    string // dispatch or scaleset
	hib     string // what the metadata service says hibernation/configured is
	table   bool   // the image has ro_syn
	nftFail string // "", apply (the -f transaction), flush, or all
	route   string // what `ip -4 -o route get` prints
	timer   bool   // systemctl stop of the timer succeeds
	runs    int    // how many times the park step runs before the tail (idempotence)
}

func goodMachine() rosynMachine {
	return rosynMachine{mode: "dispatch", hib: "true", table: true, timer: true,
		route: `1.1.1.1 via 172.31.0.1 dev enp39s0 src 172.31.13.71 uid 0 \    cache`}
}

// runRosyn runs boot.sh's rendered tail, from uptime_s() on (so rosyn() and the dispatch branch's call to it), with nft, ip,
// systemctl and curl replaced by programs that record their calls. The fake nft keeps the chain in a file: a -f transaction
// replaces it with the transaction's add rules, a flush empties it.
func runRosyn(t *testing.T, m rosynMachine) rosynRun {
	t.Helper()
	got := renderBoot(t, bootScript, m.mode)
	i := strings.Index(got, "uptime_s() {")
	if i < 0 {
		t.Fatal("boot.sh has no uptime_s")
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
	fake("nft", `echo "nft $*" >> "$LOG"
case "$1 $2" in
  "list table") [ "$TABLE" = 1 ]; exit ;;
  "-f -")
    in=$(cat)
    printf '%s\n' "$in" | sed 's/^/stdin: /' >> "$LOG.in"
    if [ "$NFT_FAIL" = apply ] || [ "$NFT_FAIL" = all ]; then exit 1; fi
    # a transaction of flush then add replaces the chain with the rules it adds
    printf '%s\n' "$in" | sed -n 's/^add rule ip ro_syn post //p' | tail -1 > "$CHAIN" ;;
  "flush chain")
    if [ "$NFT_FAIL" = flush ] || [ "$NFT_FAIL" = all ]; then exit 1; fi
    : > "$CHAIN" ;;
esac
exit 0
`)
	fake("ip", `echo "ip $*" >> "$LOG"; printf '%s\n' "$ROUTE"; [ -n "$ROUTE" ]`)
	fake("systemctl", `echo "systemctl $*" >> "$LOG"; [ "$TIMER" = 1 ]`)
	fake("curl", `case "$*" in *hibernation/configured*) echo "curl hibernation/configured" >> "$LOG"; printf '%s' "$HIB" ;; esac`)
	log := filepath.Join(dir, "calls")
	chain := filepath.Join(dir, "chain")
	if err := os.WriteFile(chain, []byte(roSynMasq+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	pre := ""
	for n := 1; n < m.runs; n++ {
		pre += "rosyn\n"
	}
	script := `bootlog=` + filepath.Join(dir, "boot") + `
SP=` + dir + `/spool; echo 0 > $SP.sent; : > $SP
L=https://203.0.113.1:8443; PIN=sha256//pin; SENDER=1; T=token
call() { echo "call $*" >> $bootlog; case $1 in agent) echo 410 ;; jit) echo 410 ;; esac; }
mark() { :; }; send() { :; }; sleep() { :; }; kill() { :; }
python3() { echo "python3 $*" >> $bootlog; }
poweroff() { echo poweroff >> $bootlog; }
HR=` + dir + `/hydrated; mkdir -p $HR
` + got[i:]
	script = strings.Replace(script, "if [ '"+m.mode+"' = dispatch ]; then\n", "if [ '"+m.mode+"' = dispatch ]; then\n"+pre, 1)
	cmd := exec.Command("bash", "-c", script)
	table, route, timer := "0", m.route, "0"
	if m.table {
		table = "1"
	}
	if m.timer {
		timer = "1"
	}
	cmd.Env = append(os.Environ(), "PATH="+bin+":"+os.Getenv("PATH"), "LOG="+log, "CHAIN="+chain,
		"TABLE="+table, "NFT_FAIL="+m.nftFail, "HIB="+m.hib, "ROUTE="+route, "TIMER="+timer)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	if out, err := cmd.Output(); err != nil {
		t.Fatalf("boot.sh's tail failed (%v): %s%s", err, out, stderr.String())
	}
	read := func(p string) []string {
		raw, _ := os.ReadFile(p)
		s := strings.TrimSpace(string(raw))
		if s == "" {
			return nil
		}
		return strings.Split(s, "\n")
	}
	c, _ := os.ReadFile(chain)
	// nft's stdin lines sit beside its calls, in the order the log has them.
	calls := read(log)
	if in := read(log + ".in"); len(in) > 0 {
		calls = append(calls, in...)
	}
	return rosynRun{calls: calls, chain: strings.TrimSpace(string(c)), stderr: stderr.String(), boot: read(filepath.Join(dir, "boot"))}
}

func (r rosynRun) called(prefix string) int {
	n := 0
	for _, c := range r.calls {
		if strings.HasPrefix(c, prefix) {
			n++
		}
	}
	return n
}

func (r rosynRun) bootReached(want string) bool {
	for _, b := range r.boot {
		if strings.HasPrefix(b, want) {
			return true
		}
	}
	return false
}

// A machine launched able to hibernate on an image with ro_syn parks with the masquerade swapped for snat to its own
// address, in one transaction, the 120 s timer stopped, and says nothing.
func TestAHibernatingMachineSwapsRoSynsMasqueradeForSnatToItsAddress(t *testing.T) {
	r := runRosyn(t, goodMachine())
	wantStdin := []string{
		"stdin: flush chain ip ro_syn post",
		"stdin: add rule ip ro_syn post " + roSynSnat,
	}
	for _, w := range append([]string{"systemctl stop runs-on-syn-reroll-stop.timer", "nft list table ip ro_syn", "nft -f -"}, wantStdin...) {
		if !contains(r.calls, w) {
			t.Errorf("calls %q lack %q", r.calls, w)
		}
	}
	if r.chain != roSynSnat {
		t.Errorf("the chain ends as %q, want %q", r.chain, roSynSnat)
	}
	if strings.Contains(r.chain, "masquerade") {
		t.Errorf("the chain still masquerades: %q", r.chain)
	}
	if r.called("nft flush") != 0 {
		t.Errorf("the chain was flushed on its own: %q", r.calls)
	}
	if r.stderr != "" {
		t.Errorf("a success wrote %q, want silence", r.stderr)
	}
	if !r.bootReached("call agent") || !r.bootReached("poweroff") {
		t.Errorf("the boot did not go on: %q", r.boot)
	}
	stop, apply := indexOf(r.calls, "systemctl stop runs-on-syn-reroll-stop.timer"), indexOf(r.calls, "nft -f -")
	if stop < 0 || apply < 0 || stop > apply {
		t.Errorf("the timer must stop before the rule is rewritten, or its flush could follow: %q", r.calls)
	}
}

// A machine whose image has no ro_syn is left alone: nothing is changed and nothing is said.
func TestAMachineWhoseImageHasNoRoSynChangesNothing(t *testing.T) {
	m := goodMachine()
	m.table = false
	r := runRosyn(t, m)
	if r.called("nft -f") != 0 || r.called("nft flush") != 0 || r.called("systemctl") != 0 {
		t.Errorf("a machine with no ro_syn was changed: %q", r.calls)
	}
	if r.chain != roSynMasq {
		t.Errorf("the chain ends as %q, want it as the image has it", r.chain)
	}
	if r.stderr != "" || !r.bootReached("call agent") {
		t.Errorf("stderr %q, boot %q", r.stderr, r.boot)
	}
}

// A machine that cannot hibernate (cold) keeps RunsOn's behaviour exactly: its table is not even read, nor is the timer
// touched. So does any machine that is not a dispatch machine.
func TestAMachineThatCannotHibernateKeepsRunsOnsBehaviour(t *testing.T) {
	for name, m := range map[string]rosynMachine{
		"hibernation off":     func() rosynMachine { m := goodMachine(); m.hib = "false"; return m }(),
		"metadata unreadable": func() rosynMachine { m := goodMachine(); m.hib = ""; return m }(),
		"scale set":           func() rosynMachine { m := goodMachine(); m.mode = "scaleset"; return m }(),
	} {
		r := runRosyn(t, m)
		if r.called("nft") != 0 || r.called("systemctl") != 0 || r.called("ip") != 0 {
			t.Errorf("%s: the machine was touched: %q", name, r.calls)
		}
		if r.chain != roSynMasq || r.stderr != "" {
			t.Errorf("%s: chain %q, stderr %q", name, r.chain, r.stderr)
		}
	}
}

// nft refusing the transaction (a RunsOn image that renamed its set) flushes the chain, as RunsOn's own timer would at
// 120 s, says why, and the boot goes on to ask for work.
func TestWhenNftRefusesTheSnatRuleTheChainIsFlushedAndTheBootGoesOn(t *testing.T) {
	m := goodMachine()
	m.nftFail = "apply"
	r := runRosyn(t, m)
	if r.called("nft flush chain ip ro_syn post") != 1 {
		t.Errorf("the fallback did not flush the chain once: %q", r.calls)
	}
	if r.chain != "" {
		t.Errorf("the chain ends as %q, want it empty", r.chain)
	}
	if !strings.Contains(r.stderr, "nft refused the snat rule for 172.31.13.71: flushing ro_syn") {
		t.Errorf("stderr %q does not say why", r.stderr)
	}
	if !r.bootReached("call agent") || !r.bootReached("python3") && !r.bootReached("poweroff") {
		t.Errorf("the boot did not go on: %q", r.boot)
	}
}

// With nft failing every call the step still ends 0: the park is never blocked.
func TestWhenNftFailsEvenToFlushTheBootStillGoesOn(t *testing.T) {
	m := goodMachine()
	m.nftFail = "all"
	r := runRosyn(t, m)
	if !strings.Contains(r.stderr, "nft could not flush ro_syn either") {
		t.Errorf("stderr %q", r.stderr)
	}
	if !r.bootReached("call agent") || !r.bootReached("poweroff") {
		t.Errorf("the boot did not go on: %q", r.boot)
	}
}

// No source address (no route yet) cannot name a snat target: the chain is flushed and the reason logged.
func TestWithNoSourceAddressTheChainIsFlushedAndTheReasonLogged(t *testing.T) {
	m := goodMachine()
	m.route = ""
	r := runRosyn(t, m)
	if r.called("nft -f") != 0 || r.called("nft flush chain ip ro_syn post") != 1 || r.chain != "" {
		t.Errorf("calls %q, chain %q: want one flush and no transaction", r.calls, r.chain)
	}
	if !strings.Contains(r.stderr, "no source address") || !r.bootReached("call agent") {
		t.Errorf("stderr %q, boot %q", r.stderr, r.boot)
	}
}

// A timer that will not stop is said, and the rule is still rewritten (it is then flushed at 120 s, the fallback).
func TestATimerThatWillNotStopIsLoggedAndTheRuleIsStillRewritten(t *testing.T) {
	m := goodMachine()
	m.timer = false
	r := runRosyn(t, m)
	if !strings.Contains(r.stderr, "the 120 s flush timer did not stop") || r.chain != roSynSnat || !r.bootReached("call agent") {
		t.Errorf("stderr %q, chain %q, boot %q", r.stderr, r.chain, r.boot)
	}
}

// A second run (a retried boot step, a machine resumed and parked again) leaves the same one rule.
func TestRunningTheParkStepAgainLeavesTheSameOneRule(t *testing.T) {
	m := goodMachine()
	m.runs = 3
	r := runRosyn(t, m)
	if r.chain != roSynSnat || strings.Count(r.chain, "snat") != 1 {
		t.Errorf("the chain ends as %q after three runs, want %q once", r.chain, roSynSnat)
	}
	if got := r.called("nft -f -"); got != 3 {
		t.Errorf("%d transactions, want 3 (one per run): %q", got, r.calls)
	}
	if r.stderr != "" {
		t.Errorf("stderr %q", r.stderr)
	}
}

// Boot-path guards: the step is a function called as `rosyn || :` in the dispatch branch only, before the first ask
// for work, and nothing in it can end the boot.
func TestRosynIsCalledOnlyInTheDispatchBranchBeforeTheFirstAskAndCannotEndTheBoot(t *testing.T) {
	src := string(bootScript)
	fn := regexp.MustCompile(`(?s)\nrosyn\(\) \{\n.*?\n\}\n`).FindString(src)
	if fn == "" {
		t.Fatal("boot.sh has no rosyn function")
	}
	if regexp.MustCompile(`\bexit\b|\bset -e`).MatchString(fn) {
		t.Errorf("rosyn can end the boot:\n%s", fn)
	}
	if calls := regexp.MustCompile(`(?m)^\s*rosyn\b.*$`).FindAllString(strings.Replace(src, fn, "", 1), -1); len(calls) != 1 || !strings.HasPrefix(strings.TrimSpace(calls[0]), "rosyn || :") {
		t.Errorf("rosyn must be called once, as `rosyn || :`: %q", calls)
	}
	branch := src[strings.Index(src, "if [ '@MODE@' = dispatch ]; then"):]
	if !strings.HasPrefix(strings.SplitN(branch, "\n", 2)[1], "  rosyn || :") {
		t.Errorf("the dispatch branch does not start with the park step:\n%s", branch[:200])
	}
	if strings.Index(branch, "rosyn || :") > strings.Index(branch, "call agent") {
		t.Error("the park step comes after the first ask for work")
	}
	hib, err := hibUserData(bootScript, 30)
	if err != nil || !strings.Contains(hib, "rosyn || :") || !strings.Contains(hib, "snat to %s fully-random") {
		t.Errorf("a hibernated pool's user data lacks the step: %v", err)
	}
}

func contains(xs []string, x string) bool { return indexOf(xs, x) >= 0 }

func indexOf(xs []string, x string) int {
	for i, v := range xs {
		if v == x {
			return i
		}
	}
	return -1
}
