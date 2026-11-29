#!/bin/bash
# test-all.sh on small trees it is copied into: a tree where a bash suite, a Python suite or a Go test fails makes it FAIL and names the suite; a
# new suite is found with no edit; a suite that calls aws or gh with no fake of its own fails, even when it swallows the failure, and never
# reaches a real one; no credential reaches a suite. Needs bash, python3 and go.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }

# A tree with test-all.sh and its guard in <dir>/pull, one passing suite of each kind and one Go module.
mk() {
  local d=$T/$1/pull; rm -rf "$T/$1"; mkdir -p "$d/deploy" "$d/tools/t" "$d/testdata"
  cp "$here/test-all.sh" "$d/"; chmod 755 "$d/test-all.sh"; cp -R "$here/testdata/no-real-cli" "$d/testdata/"
  printf 'module fixture\n' > "$d/go.mod"
  printf 'package fixture\n\nimport "testing"\n\nfunc TestOne(t *testing.T) {}\n' > "$d/one_test.go"
  printf 'echo "ok    a"\n' > "$d/deploy/a_test.sh"
  printf 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_one(self):\n        self.assertTrue(True)\n\n\nunittest.main()\n' > "$d/tools/t/test_t.py"
  echo "$d"
}
# go: the fixture tree's own Go toolchain needs no network, a module of no dependencies.
run() { OUT=$(cd "$1" && shift && env TESTALL_LOGS="$T/logs" "$@" 2>&1); RC=$?; }
has() { printf '%s\n' "$OUT" | grep -qE -- "$1"; }

d=$(mk green)
run "$d" bash test-all.sh
[ $RC = 0 ] && has '^test-all: PASS$'; check $? "a tree whose suites all pass is test-all: PASS (rc $RC)"; [ $RC = 0 ] || printf '%s\n' "$OUT" | tail -12 | sed 's/^/      /'
has '^PASS deploy/a_test.sh ' && has '^PASS tools/t/test_t.py ' && has '^PASS go test \. ' && has '^PASS go vet \. '; check $? "it prints a line for each bash, Python, go test and go vet suite"
has '^commit tree$'; check $? "outside a checkout it names the commit as 'tree'"
has '^PASS deploy/a_test.sh +ok +1 +fail +0 +exit +0 '; check $? "a suite's line has its ok and fail counts, its exit code and its seconds"

d=$(mk bash-fails); printf 'echo "FAIL  the thing"; exit 1\n' > "$d/deploy/b_test.sh"
run "$d" bash test-all.sh
[ $RC != 0 ] && has '^FAIL deploy/b_test.sh ' && has '^test-all: FAIL \(deploy/b_test.sh\)$'; check $? "a failing bash suite makes it FAIL and names the suite (rc $RC)"

d=$(mk py-fails); printf 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.assertEqual(1, 2)\n\n\nunittest.main()\n' > "$d/tools/t/test_bad.py"
run "$d" bash test-all.sh
[ $RC != 0 ] && has '^FAIL tools/t/test_bad.py +ok +0 +fail +1 ' && has '^test-all: FAIL \(tools/t/test_bad.py\)$'; check $? "a failing Python test makes it FAIL and names the file, with its count"

d=$(mk bash-fail-rc0); printf 'echo "ok    a"; echo "FAIL  printed but exit 0"\n' > "$d/deploy/f_test.sh"
run "$d" bash test-all.sh
[ $RC != 0 ] && has '^FAIL deploy/f_test.sh .*exited 0' && has '^test-all: FAIL \(deploy/f_test.sh\)$'; check $? "a bash suite that prints a failure but exits 0 makes it FAIL (rc $RC)"

d=$(mk py-no-main); printf 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_never_run(self):\n        self.assertEqual(1, 2)\n' > "$d/tools/t/test_nomain.py"
run "$d" bash test-all.sh
[ $RC != 0 ] && has '^FAIL tools/t/test_nomain.py .*no unittest result' && has '^test-all: FAIL \(tools/t/test_nomain.py\)$'; check $? "a Python test file that never runs its tests (no unittest.main) makes it FAIL"

d=$(mk go-fails); printf 'package fixture\n\nimport "testing"\n\nfunc TestBroken(t *testing.T) { t.Fatal("deploy script exits 1") }\n' > "$d/broken_test.go"
run "$d" bash test-all.sh
[ $RC != 0 ] && has '^FAIL go test \. +ok +1 +fail +1 ' && has '^test-all: FAIL \(go test \.\)$'; check $? "a failing Go test makes it FAIL and names the Go suite, though every bash suite passed"
has '^PASS deploy/a_test.sh '; check $? "  ...and the bash suites still show PASS above it (what #128's runs saw)"

d=$(mk vet-fails); printf 'package fixture\n\nimport "sync"\n\nfunc F(m sync.Mutex) sync.Mutex { return m }\n' > "$d/f.go"  # copylocks: vet reports it, `go test`'s own vet does not
run "$d" bash test-all.sh
[ $RC != 0 ] && has '^test-all: FAIL \(go vet \.\)$'; check $? "a vet failure makes it FAIL and names go vet"

d=$(mk new-suite)
run "$d" bash test-all.sh; has '^PASS deploy/x_test.sh '; n=$?
printf 'echo "ok    x"\n' > "$d/deploy/x_test.sh"; mkdir -p "$d/cache/deploy"; printf 'echo "ok    y"\n' > "$d/cache/deploy/y_test.sh"
run "$d" bash test-all.sh
[ $n != 0 ] && has '^PASS deploy/x_test.sh ' && has '^PASS cache/deploy/y_test.sh '; check $? "a new deploy/x_test.sh and cache/deploy/y_test.sh are run with no edit of test-all.sh"

d=$(mk from-root); mkdir -p "$T/from-root/other"
run "$T/from-root/other" bash ../pull/test-all.sh
[ $RC = 0 ] && has '^test-all: PASS$'; check $? "it runs the same from any directory (rc $RC)"

# An aws and a gh that would be real: they write a marker the moment they run.
mkdir -p "$T/real"; for c in aws gh; do printf '#!/bin/sh\necho real >> "%s/marker"\necho "real %s"\n' "$T/real" "$c" > "$T/real/$c"; done
printf '#!/bin/sh\necho kept\n' > "$T/real/sometool"; chmod 755 "$T/real"/*

d=$(mk unfaked); printf 'aws sts get-caller-identity\n' > "$d/deploy/c_test.sh"
run "$d" env PATH="$T/real:$PATH" bash test-all.sh
[ $RC != 0 ] && has '^FAIL deploy/c_test.sh .*unfaked' && has '^test-all: FAIL \(deploy/c_test.sh\)$'; check $? "a bash suite that calls aws with no fake of its own fails, and test-all names it"
[ ! -e "$T/real/marker" ]; check $? "  ...and the real aws, ahead of it on the caller's PATH, never ran"

d=$(mk swallowed); printf 'aws s3 ls || true\ngh api /user > /dev/null 2>&1 || true\necho "ok    swallowed"\n' > "$d/deploy/d_test.sh"
run "$d" env PATH="$T/real:$PATH" bash test-all.sh
[ $RC != 0 ] && has '^FAIL deploy/d_test.sh .*2 call\(s\)' ; check $? "a suite that swallows the refused aws and gh calls still fails"
[ ! -e "$T/real/marker" ]; check $? "  ...and no real aws or gh ran"

d=$(mk py-aws); printf 'import subprocess, unittest\n\n\nclass T(unittest.TestCase):\n    def test_aws(self):\n        subprocess.run(["aws", "sts", "get-caller-identity"], capture_output=True)\n\n\nunittest.main()\n' > "$d/tools/t/test_aws.py"
run "$d" env PATH="$T/real:$PATH" bash test-all.sh
[ $RC != 0 ] && has '^FAIL tools/t/test_aws.py .*unfaked' && has '^test-all: FAIL \(tools/t/test_aws.py\)$'; check $? "a Python suite that calls aws with no fake fails though its test passes"

d=$(mk own-fake); mkdir -p "$d/deploy/testdata"; printf '#!/bin/sh\necho 243891825325\n' > "$d/deploy/testdata/aws"; chmod 755 "$d/deploy/testdata/aws"
printf 'PATH=$(cd "$(dirname "$0")" && pwd)/testdata:$PATH\n[ "$(aws sts get-caller-identity)" = 243891825325 ] && echo "ok    own fake" || echo "FAIL  own fake"\n' > "$d/deploy/e_test.sh"
run "$d" env PATH="$T/real:$PATH" bash test-all.sh
[ $RC = 0 ] && has '^PASS deploy/e_test.sh +ok +1 '; check $? "a suite whose own fake aws is ahead of the guard passes"

d=$(mk reach)
cat > "$d/deploy/f_test.sh" <<'SUITE'
command -v sometool > /dev/null && echo "ok    sometool still found" || echo "FAIL  sometool lost"
guard=$(dirname "$(command -v aws)")
for c in aws gh; do
  p=$(IFS=:; for x in $PATH; do [ "$x" = "$guard" ] && continue; [ -x "$x/$c" ] && echo "$x/$c"; done)
  [ -z "$p" ] && echo "ok    no real $c" || echo "FAIL  real $c at $p"
done
SUITE
run "$d" env PATH="$T/real:$PATH" bash test-all.sh
[ $RC = 0 ] && has '^PASS deploy/f_test.sh +ok +3 '; check $? "a suite sees the other tools of a directory that held aws and gh, and no real aws or gh anywhere on its PATH"

d=$(mk creds); printf 'for v in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_PROFILE GH_TOKEN GITHUB_TOKEN; do [ -z "${!v-}" ] && echo "ok    $v unset" || echo "FAIL  $v set"; done\n[ "$AWS_CONFIG_FILE" = /dev/null ] && [ "$AWS_SHARED_CREDENTIALS_FILE" = /dev/null ] && echo "ok    no aws files" || echo "FAIL  aws files"\n' > "$d/deploy/g_test.sh"
run "$d" env AWS_ACCESS_KEY_ID=AKIAFAKE AWS_SECRET_ACCESS_KEY=fake AWS_SESSION_TOKEN=fake AWS_PROFILE=prod GH_TOKEN=ghp_fake GITHUB_TOKEN=ghp_fake bash test-all.sh
[ $RC = 0 ] && has '^PASS deploy/g_test.sh +ok +7 '; check $? "no AWS or GitHub credential, profile or config file reaches a suite"

exit $failed
