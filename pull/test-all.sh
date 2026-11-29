#!/bin/bash
# Every suite under pull/, one at a time, under fakes, and one summary: the line a superci PR body carries. The Rust crates and
# crates/layers/conformance's Go module are not run here; CI runs them.
#
#   pull/test-all.sh            (from the repository root or from pull/)
#
# Why one script: #128 changed deploy/alarms.sh, and its builder, its reviewer and the operator each ran the deploy bash suites. The Go
# suite (alarms_scripts_test.go and the others exec deploy scripts) was nobody's, went red on main, and the next release died at build.sh's
# `go test`. Nothing here is a list to keep: the suites are found in the tree, so a new one runs without an edit.
#
#   1. every *_test.sh under pull/ (deploy/, cache/deploy/, bench/, ...), as `bash <file>` from pull/
#   2. every test_*.py and *_test.py under pull/, as `python3 -B <file>` from its own directory
#   3. `go test -count=1 -timeout 40m ./...` in each Go module (pull/, pull/cache/)
#   4. `go vet ./...` in each
#
# It never reaches AWS or GitHub. Every step runs with no AWS or GitHub credential in its environment, no AWS config, no instance-metadata
# lookup (an EC2 host's role would answer it) and an empty gh config directory (gh keeps its login there), and with testdata/no-real-cli's aws
# and gh first on PATH. Those two refuse every call and write it to $TESTALL_REFUSALS, so a suite that has no fake of its own fails when it
# reaches them even if it swallows the failure. A suite's own fake (PATH=testdata:$PATH) is ahead of them and answers as before. The real aws
# and gh are also taken off PATH (a directory that holds one is mirrored without it), so that a suite that rebuilds its PATH from the
# inherited one cannot reach them either; test-all fails before any suite runs if it cannot show that. A suite that builds PATH from literal
# system directories (PATH=/usr/bin:/bin), `env -i` or a login shell can still reach a real aws or gh: closing that needs a mount namespace,
# which this host refuses. No suite does it (#133's review found and fixed the one that did); a new one must keep a fake first.
#
# Output: a line per suite (PASS or FAIL, ok and fail counts, the exit code, seconds), the commit it ran on, then
# `test-all: PASS` or `test-all: FAIL (<suites>)`. Exit 0 only on PASS. Each suite's full output is in the log directory it names;
# a failed suite's failing lines go to stderr.
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$here" || exit 2
start=$SECONDS
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
logs=${TESTALL_LOGS:-$(mktemp -d)}; mkdir -p "$logs"
refusals=$tmp/refusals

# The commit: this checkout's HEAD, with "+dirty" when pull/ differs from it, else "tree" (an unpacked archive).
if sha=$(git -C "$here" rev-parse HEAD 2> /dev/null) && [ -n "$(git -C "$here" rev-parse --show-toplevel 2> /dev/null)" ]; then
  commit=$sha; [ -z "$(git -C "$here" status --porcelain -- . 2> /dev/null)" ] || commit="$sha+dirty"
else commit=tree; fi

# The PATH of every step: the refusing aws and gh, then the machine's PATH with the real aws and gh taken out. A directory that holds one is
# mirrored (a symlink to each of its other entries) so that the rest of what it holds still runs.
fakes=$tmp/fakes; mkdir -p "$fakes"
install -m 755 testdata/no-real-cli/aws testdata/no-real-cli/gh "$fakes"
clean=""; n=0
IFS=: read -r -a dirs <<< "$PATH"
for d in "${dirs[@]}"; do
  [ -n "$d" ] && [ -d "$d" ] || continue
  if [ -x "$d/aws" ] || [ -x "$d/gh" ]; then
    n=$((n + 1)); mkdir -p "$tmp/mirror$n"
    find "$d" -mindepth 1 -maxdepth 1 ! -name aws ! -name gh -exec ln -s -t "$tmp/mirror$n" {} + 2> /dev/null
    d=$tmp/mirror$n
  fi
  clean=$clean${clean:+:}$d
done
mkdir -p "$tmp/gh-config"

guarded() {
  env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN -u AWS_PROFILE -u AWS_DEFAULT_REGION -u AWS_REGION \
    -u AWS_WEB_IDENTITY_TOKEN_FILE -u AWS_CONTAINER_CREDENTIALS_FULL_URI -u AWS_CONTAINER_CREDENTIALS_RELATIVE_URI -u AWS_ENDPOINT_URL \
    -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN \
    AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true GH_CONFIG_DIR="$tmp/gh-config" \
    PATH="$fakes:$clean" TESTALL_REFUSALS="$refusals" PYTHONDONTWRITEBYTECODE=1 "$@"
}

printf 'test-all: every pull/ suite under fakes, from %s\n' "$here"
# No step can reach a real aws or gh: both resolve to the refusing fakes, and nothing else on the PATH holds one.
bad=""
for c in aws gh; do
  got=$(guarded bash -c "command -v $c")
  [ "$got" = "$fakes/$c" ] || bad="$bad $c resolves to ${got:-nothing} (not the refusing fake);"
  for d in $(guarded bash -c 'IFS=:; for d in $PATH; do echo "$d"; done'); do
    [ "$d" = "$fakes" ] || [ ! -x "$d/$c" ] || bad="$bad a real $c is reachable in $d;"
  done
done
if [ -n "$bad" ]; then echo "preflight FAIL:$bad"; echo "commit $commit"; echo "test-all: FAIL (preflight)"; exit 1; fi
echo "preflight ok: aws and gh resolve to testdata/no-real-cli, no real one is on the PATH"

failed=()
# run_suite <name> <dir> <command...>: the suite's one line; a nonzero exit or a call that reached a refusing fake fails it.
run_suite() {
  local name=$1 dir=$2; shift 2
  local log="$logs/$(printf '%s' "$name" | tr -c 'A-Za-z0-9._\n' '_').log" t0=$SECONDS rc ok fail why=""
  : > "$refusals"
  (cd "$dir" && guarded "$@") > "$log" 2>&1; rc=$?
  case $name in
    go\ test*) ok=$(grep -c '^--- PASS' "$log"); fail=$(grep -c '^--- FAIL' "$log") ;;
    *.py)
      ok=$(sed -n 's/^Ran \([0-9]*\) test.*/\1/p' "$log" | tail -1); ok=${ok:-0}
      fail=$(sed -n 's/^FAILED (\(.*\))$/\1/p' "$log" | tail -1 | grep -o '[0-9]\+' | awk '{ n += $1 } END { print n + 0 }')
      ok=$((ok - fail))
      # A test file that never calls unittest.main() runs nothing and exits 0: no "Ran N" line is a failure, not a pass.
      grep -q '^Ran [0-9]* test' "$log" || { [ "$rc" != 0 ] || rc=96; why=" (no unittest result: the file ran no test)"; } ;;
    *) ok=$(grep -c '^ok ' "$log"); fail=$(grep -c '^FAIL' "$log") ;;
  esac
  # A suite that prints a failure but exits 0 still fails.
  if [ "$fail" -gt 0 ] && [ "$rc" = 0 ]; then rc=95; why="$why (it printed $fail failure(s) and exited 0)"; fi
  if [ -s "$refusals" ]; then
    [ "$rc" != 0 ] || rc=97
    why=" (unfaked: $(wc -l < "$refusals") call(s) to aws/gh with no fake ahead of the guard, first: $(head -1 "$refusals" | cut -c1-80))"
    { echo "--- refusals ---"; cat "$refusals"; } >> "$log"
  fi
  local verdict=PASS; [ "$rc" = 0 ] || verdict=FAIL
  printf '%s %-52s ok %4d  fail %3d  exit %3d  %4ds%s\n' "$verdict" "$name" "$ok" "$fail" "$rc" $((SECONDS - t0)) "$why"
  if [ "$verdict" = FAIL ]; then
    failed+=("$name")
    { echo "--- $name (full log: $log)"; grep -E '^(FAIL|ERROR|--- FAIL|panic|no-real-cli|refusing)' "$log" | head -20; tail -8 "$log"; } >&2
  fi
}

mapfile -t bash_suites < <(find . -name '*_test.sh' ! -path '*/testdata/*' ! -path '*/node_modules/*' | sed 's|^\./||' | sort)
mapfile -t py_suites < <(find . \( -name 'test_*.py' -o -name '*_test.py' \) ! -path '*/testdata/*' ! -path '*/fixtures/*' ! -path '*/node_modules/*' | sed 's|^\./||' | sort)
mapfile -t go_mods < <(find . -name go.mod ! -path '*/testdata/*' ! -path '*/node_modules/*' -exec dirname {} \; | sed 's|^\./||' | sort)

for s in "${bash_suites[@]}"; do run_suite "$s" "$here" bash "$s"; done
for s in "${py_suites[@]}"; do run_suite "$s" "$here/$(dirname "$s")" python3 -B "$(basename "$s")"; done
for m in "${go_mods[@]}"; do run_suite "go test $m" "$here/$m" go test -count=1 -timeout 40m -v ./...; done
for m in "${go_mods[@]}"; do run_suite "go vet $m" "$here/$m" go vet ./...; done

echo "logs $logs  ($((SECONDS - start))s)"
echo "commit $commit"
if [ ${#failed[@]} = 0 ]; then echo "test-all: PASS"; exit 0; fi
list=$(printf '%s, ' "${failed[@]}"); echo "test-all: FAIL (${list%, })"; exit 1
