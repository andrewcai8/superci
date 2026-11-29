#!/bin/bash
# actions-drift.sh against the fixture repository of tools/actionarchive (no network): a list that lacks a pin of the repository is
# caught, as a warning where a release runs it and a failure where the image build does. Run by actions_drift_test.go; needs
# bash and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
D=$here/actions-drift.sh F=$here/../tools/actionarchive/testdata
export ACTIONS_DRIFT_SOURCE="dir $F/repo" ACTIONS_DRIFT_REMOTE=$F/remote
unset ACTIONS_DRIFT ACTIONS_DRIFT_SKIP
FULL=$T/full.list; grep -v '^#' "$F/expected.list" > "$FULL"
GONE=$(sed -n 3p "$FULL")                 # aws-actions/configure-aws-credentials: a pin only a local composite's composite names
grep -vxF "$GONE" "$FULL" > "$T/lacking.list"
run() { OUT=$("$@" 2>&1); RC=$?; }

run bash "$D" "$FULL"
[ $RC = 0 ] && grep -qF "the archive list holds every remote action pin of dir " <<< "$OUT"; check $? "a list that holds every pin of the repository passes"
run bash "$D" "$T/lacking.list"
[ $RC = 0 ] && grep -qF "actions: WARNING: 1 pin(s) of dir " <<< "$OUT" && grep -qF "actions:   missing $GONE" <<< "$OUT"; check $? "a list that lacks a pin is a warning (exit 0) that names the pin, by default"
grep -qF "actionarchive.py gen --dir " <<< "$OUT" && grep -qF "pull/deploy/image.sh" <<< "$OUT"; check $? "and says how to refresh the list and that a new image follows"
ACTIONS_DRIFT=fail run bash "$D" "$T/lacking.list"
[ $RC = 1 ] && grep -qF "actions: FAIL: 1 pin(s)" <<< "$OUT" && grep -qF "missing $GONE" <<< "$OUT"; check $? "and fails (exit 1) where the image build runs it, naming the pin"
ACTIONS_DRIFT=fail run bash "$D" "$FULL"
[ $RC = 0 ]; check $? "a complete list passes there too"
# A pin that moved: the list has the old sha, the repository the new.
sed "s/^actions\/checkout@.*/actions\/checkout@$(printf 'a%.0s' $(seq 40))/" "$FULL" > "$T/moved.list"
ACTIONS_DRIFT=fail run bash "$D" "$T/moved.list"
[ $RC = 1 ] && grep -qF "missing actions/checkout@1111111111111111111111111111111111111111" <<< "$OUT"; check $? "a pin that moved (the list still has its old sha) is a missing pin"
# A source it cannot read is never a pass in fail mode and is said in warn mode.
ACTIONS_DRIFT_SOURCE="git $T/nothing HEAD" ACTIONS_DRIFT=fail run bash "$D" "$FULL"
[ $RC = 1 ] && grep -qF "could not read git " <<< "$OUT"; check $? "a repository it cannot read fails the image build"
ACTIONS_DRIFT_SOURCE="git $T/nothing HEAD" run bash "$D" "$FULL"
[ $RC = 0 ] && grep -qF "actions: WARNING: could not read git " <<< "$OUT"; check $? "and is a warning at a release"
# The skip needs a reason.
ACTIONS_DRIFT_SKIP="github is down" run bash "$D" "$T/lacking.list"
[ $RC = 0 ] && grep -qF "drift check SKIPPED: github is down" <<< "$OUT"; check $? "ACTIONS_DRIFT_SKIP=<reason> skips the check and says why"
ACTIONS_DRIFT_SKIP="" run bash "$D" "$T/lacking.list"
[ $RC = 1 ] && grep -qF "ACTIONS_DRIFT_SKIP needs a reason" <<< "$OUT"; check $? "and an empty reason is refused"
# Where it runs.
grep -q 'actions-drift.sh' "$here/release.sh"; check $? "release.sh runs it (a warning)"
grep -q 'actions-drift.sh' "$here/verify-release.sh"; check $? "verify-release.sh runs it (a warning)"
grep -q 'ACTIONS_DRIFT=fail .*actions-drift.sh' "$here/image.sh"; check $? "image.sh runs it before it builds, and fails on a drift"
exit $failed
