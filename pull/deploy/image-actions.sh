#!/bin/bash
# superci-image: actions
# What image.sh bakes beside image-setup.sh, as root on the same builder: the action archives the runner reads instead of
# downloading. A job's "Set up job" and each local composite action's own start download every remote action from GitHub, and
# those downloads stall (Nov 28: 18 of 44 stalled legs of one night were an action tarball; the stalls are in a machine's first
# seconds, so a job waits on them). The runner (2.338.2) looks for <cache>/<owner>_<repo>/<sha>.tar.gz first, the directory
# being ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE, copies it to the job's temp directory and unpacks it as it would a download; with
# no file there it downloads, so a pin this image lacks costs the download it costs today and never fails a job.
#
# Each line of the list (image.sh puts it at /run/superci-action-archives.list; it is pull/actions/archive.list) is
# owner/repo@sha. The archive is fetched from the API's tarball URL, the one the runner is given and the one the image's own
# archives came from (the same bytes: a codeload tar.gz differs, in its top directory's name), and is kept only when it is
# gzip, holds one top-level directory and names the pinned commit in its pax header (`git archive` writes comment=<sha>).
# A missing archive, a bad one or a bad list line stops the build: the image is never made with fewer archives than listed.
# An archive the image already holds (the RunsOn image keeps some) is checked and kept, not fetched again.
#
# Also: the list is kept in the image (/usr/local/share/superci/action-archives.list, what image.sh's proof checks the machine
# against) and ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE is set in /etc/environment, which the image already does; the step makes it so
# when it is not, and says so. boot.sh does not set it: sudo's pam_env gives the runner /etc/environment (measured on a machine
# of the image: `sudo -u runner -H env` has it).
set -euo pipefail
CACHE=/opt/actionarchivecache LIST=/run/superci-action-archives.list ENVFILE=/etc/environment KEEP=/usr/local/share/superci/action-archives.list API=https://api.github.com
if [ "${SUPERCI_TEST:-}" = 1 ]; then
  CACHE=${ACTIONS_CACHE:-$CACHE} LIST=${ACTIONS_LIST:-$LIST} ENVFILE=${ACTIONS_ENVFILE:-$ENVFILE} KEEP=${ACTIONS_KEEP:-$KEEP} API=${ACTIONS_API:-$API}
fi
fail() { echo "actions: FAIL: $*" >&2; exit 1; }
[ -s "$LIST" ] || fail "no list at $LIST"

# verify <file> <sha>: the file is a gzip tarball of one top-level directory, of that commit.
verify() {
  local f=$1 sha=$2 tops head
  gzip -t "$f" 2> /dev/null || { echo "not a gzip file"; return 1; }
  tops=$(tar -tzf "$f" 2> /dev/null | awk -F/ 'NF { print $1 }' | sort -u | wc -l) || tops=0
  [ "$tops" = 1 ] || { echo "$tops top-level directories, not one"; return 1; }
  head=$(gzip -dc "$f" 2> /dev/null | head -c 4096 | tr -d '\0' || true)
  grep -aqF "comment=$sha" <<< "$head" || { echo "its pax header does not name commit $sha"; return 1; }
}

got=0 kept=0 bytes=0 n=0
mkdir -p "$CACHE"
tmp=$(mktemp -d "$CACHE/.fetch.XXXXXX"); trap 'rm -rf "$tmp"' EXIT
while IFS= read -r line || [ -n "$line" ]; do
  line=${line%%#*}; line=${line//[[:space:]]/}
  [ -n "$line" ] || continue
  [[ $line =~ ^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)@([0-9a-f]{40})$ ]] || fail "list line '$line' is not owner/repo@<40 hex sha>"
  owner=${BASH_REMATCH[1]} repo=${BASH_REMATCH[2]} sha=${BASH_REMATCH[3]}
  n=$((n + 1))
  dir=$CACHE/${owner}_${repo} file=$dir/$sha.tar.gz
  if [ -f "$file" ] && why=$(verify "$file" "$sha"); then
    kept=$((kept + 1))
  else
    [ ! -e "$file" ] || echo "actions: $owner/$repo@$sha is in the image but unusable ($why): fetching it again"
    curl -fsSL --retry 5 --retry-delay 2 --retry-all-errors --connect-timeout 10 --max-time 180 -o "$tmp/a.tar.gz" "$API/repos/$owner/$repo/tarball/$sha" \
      || fail "could not download $owner/$repo@$sha ($API/repos/$owner/$repo/tarball/$sha)"
    why=$(verify "$tmp/a.tar.gz" "$sha") || fail "the archive of $owner/$repo@$sha is bad: $why"
    install -d -m 755 "$dir"
    install -m 644 "$tmp/a.tar.gz" "$file.new" && mv -f "$file.new" "$file"
    got=$((got + 1))
  fi
  bytes=$((bytes + $(stat -c %s "$file")))
done < "$LIST"
[ "$n" -gt 0 ] || fail "the list holds no archive"

# The cache variable: the runner reads it from the environment its service gives it.
want="ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/opt/actionarchivecache"
touch "$ENVFILE"
if grep -qxF "$want" "$ENVFILE" && [ "$(grep -c '^ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=' "$ENVFILE")" = 1 ]; then
  echo "actions: $ENVFILE already sets ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE"
else
  { grep -v '^ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=' "$ENVFILE" || true; echo "$want"; } > "$tmp/environment"
  cat "$tmp/environment" > "$ENVFILE"
  echo "actions: set ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE in $ENVFILE (the image did not)"
fi
install -d -m 755 "$(dirname "$KEEP")"
install -m 644 "$LIST" "$KEEP"
echo "actions: $n archives in $CACHE ($got fetched, $kept already in the image), $bytes bytes"
