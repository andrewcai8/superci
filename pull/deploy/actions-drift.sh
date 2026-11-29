#!/bin/bash
# Says whether the checked-in action archive list (pull/actions/archive.list, what image.sh bakes into the machine image) holds
# every remote action pin megpt-mono's workflows use now. A pin the image lacks is not an error for a job (the runner falls back
# to the download the cache would have saved), so what a missing pin costs is the stall exposure the cache exists to remove.
#
#   pull/deploy/actions-drift.sh [LIST]          LIST defaults to pull/actions/archive.list
#
# What it does with a drift depends on where it runs, because a stale list costs differently there:
#   ACTIONS_DRIFT=warn  (default; release.sh, verify-release.sh)  prints the missing pins and the refresh command, exits 0. A
#                       release carries the listener and the machines' boot, not the image: megpt-mono moving one pin (about once
#                       a month) must not hold a rollback or an unrelated fix, and the fix is an image build (tens of minutes).
#   ACTIONS_DRIFT=fail  (image.sh, before it builds)  exits 1 on a drift and on a repository it cannot read. An image takes
#                       the list for its whole life, and building it with a stale list wastes the build and keeps the miss.
# ACTIONS_DRIFT_SKIP=<reason> skips the check and says why (an empty reason is refused, as TEMPLATES_SKIP's is).
# ACTIONS_DRIFT_SOURCE says where megpt-mono is read, and only read: "gh Authentic-Intelligence/megpt-mono main" (default: the
# repository at GitHub through gh, one GraphQL call), "git <repo> <ref>" or "dir <root>" (tools/actionarchive).
# ACTIONS_DRIFT_REMOTE is actionarchive.py's --remote (default raw: a remote composite action's own pins are followed).
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
LIST=${1:-$here/../actions/archive.list}
MODE=${ACTIONS_DRIFT:-warn}
TOOL=$here/../tools/actionarchive/actionarchive.py
case $MODE in warn | fail) ;; *) echo "actions: ACTIONS_DRIFT is '$MODE', not warn or fail" >&2; exit 1 ;; esac
if [ -n "${ACTIONS_DRIFT_SKIP+set}" ]; then
  [ -n "${ACTIONS_DRIFT_SKIP//[[:space:]]/}" ] || { echo "actions: ACTIONS_DRIFT_SKIP needs a reason (ACTIONS_DRIFT_SKIP=<reason>), or unset it to run the check" >&2; exit 1; }
  echo "actions: drift check SKIPPED: $ACTIONS_DRIFT_SKIP"
  exit 0
fi
read -ra SRC <<< "${ACTIONS_DRIFT_SOURCE:-gh Authentic-Intelligence/megpt-mono main}"
case ${SRC[0]:-} in dir | git | gh) ;; *) echo "actions: ACTIONS_DRIFT_SOURCE must start with dir, git or gh" >&2; exit 1 ;; esac
[ -f "$LIST" ] || { echo "actions: no list at $LIST" >&2; exit 1; }
out=$(python3 -I "$TOOL" check "--${SRC[0]}" "${SRC[@]:1}" --remote "${ACTIONS_DRIFT_REMOTE:-raw}" "$LIST" 2>&1)
rc=$?
what="${SRC[*]}"
refresh="python3 -I pull/tools/actionarchive/actionarchive.py gen --${SRC[0]} ${SRC[*]:1} --out pull/actions/archive.list"
verdict() { # <text>: the line a drift ends in, by mode
  if [ "$MODE" = fail ]; then echo "actions: FAIL: $1" >&2; else echo "actions: WARNING: $1" >&2; fi
}
case $rc in
  0) echo "actions: the archive list holds every remote action pin of $what"; exit 0 ;;
  1)
    grep '^missing ' <<< "$out" | sed 's/^/actions:   /' >&2
    verdict "$(grep -c '^missing ' <<< "$out") pin(s) of $what are not in $LIST: jobs using them download the action as before (and may stall). Refresh the list ($refresh), then build the image (pull/deploy/image.sh) and release"
    ;;
  *)
    sed 's/^/actions:   /' <<< "$out" >&2
    verdict "could not read $what, so the archive list is unchecked"
    ;;
esac
[ "$MODE" = fail ] && exit 1
exit 0
