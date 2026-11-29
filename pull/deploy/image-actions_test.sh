#!/bin/bash
# image-actions.sh against a scratch root with curl stubbed (it serves the archives of a fixture directory by the API's tarball
# URL): the cache is laid out as the runner reads it (<dir>/<owner>_<repo>/<sha>.tar.gz, one top-level directory), the variable is
# set once, and a missing, bad or foreign archive stops the step. Run by image_actions_test.go; needs bash, python3, tar, gzip.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
S=$here/image-actions.sh
mkdir -p "$T/bin" "$T/fix"
# curl serves $FIX/<owner>_<repo>/<sha> for $API/repos/<owner>/<repo>/tarball/<sha> and fails like `curl -f` on a 404; it logs the url.
cat > "$T/bin/curl" << 'STUB'
#!/bin/bash
out= url=
while [ $# -gt 0 ]; do case $1 in -o) out=$2; shift 2 ;; -*) shift ;; *) url=$1; shift ;; esac; done
echo "$url" >> "$CURL_LOG"
[[ $url =~ ^https://api\.github\.com/repos/([^/]+)/([^/]+)/tarball/([0-9a-f]{40})$ ]] || exit 22
f=$FIX/${BASH_REMATCH[1]}_${BASH_REMATCH[2]}/${BASH_REMATCH[3]}
[ -f "$f" ] || exit 22
cp "$f" "$out"
STUB
chmod 755 "$T/bin/curl"
export PATH=$T/bin:$PATH FIX=$T/fix CURL_LOG=$T/curl.log SUPERCI_TEST=1
A=1111111111111111111111111111111111111111 B=2222222222222222222222222222222222222222 C=3333333333333333333333333333333333333333
# mk <owner> <repo> <sha> [kind]: a tarball as the API serves one: pax global header comment=<sha>, one directory <owner>-<repo>-<sha7>.
mk() { python3 -I - "$FIX" "$1" "$2" "$3" "${4:-good}" << 'PY'
import io, os, sys, tarfile
fix, owner, repo, sha, kind = sys.argv[1:]
d = os.path.join(fix, owner + "_" + repo); os.makedirs(d, exist_ok=True)
path = os.path.join(d, sha)
if kind == "notgzip":
    open(path, "wb").write(b"<html>rate limited</html>"); sys.exit()
comment = "f" * 40 if kind == "foreign" else sha
with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": comment}) as t:
    tops = ["%s-%s-%s" % (owner, repo, sha[:7])] + (["extra-dir"] if kind == "twodirs" else [])
    for top in tops:
        ti = tarfile.TarInfo(top + "/action.yml"); body = b"name: x\n"; ti.size = len(body)
        t.addfile(ti, io.BytesIO(body))
PY
}
mk actions checkout $A; mk oven-sh setup-bun $B; mk actions cache $C
run() { # <list text> : a fresh scratch root, the step run against it
  rm -rf "$T/root"; mkdir -p "$T/root/cache" "$T/root/etc"; : > "$CURL_LOG"
  printf '%s' "$1" > "$T/root/list"
  [ -z "${ENVTEXT+x}" ] || printf '%s' "$ENVTEXT" > "$T/root/etc/environment"
  OUT=$(ACTIONS_CACHE=$T/root/cache ACTIONS_LIST=$T/root/list ACTIONS_ENVFILE=$T/root/etc/environment ACTIONS_KEEP=$T/root/keep/list ACTIONS_API=https://api.github.com bash "$S" 2>&1); RC=$?
}
LIST=$'# the list\nactions/checkout@'$A$'\noven-sh/setup-bun@'$B$' # a comment\n\nactions/cache@'$C$'\n'

# --- the layout the runner reads
ENVTEXT=$'PATH=/usr/bin\nACCEPT_EULA=Y\n' run "$LIST"
[ $RC = 0 ] && [ -f "$S" ]; check $? "the step runs on a three-line list"
ok=1
for p in "actions checkout $A" "oven-sh setup-bun $B" "actions cache $C"; do
  set -- $p; f=$T/root/cache/$1_$2/$3.tar.gz
  [ -f "$f" ] && cmp -s "$f" "$FIX/$1_$2/$3" || ok=0
done
[ $ok = 1 ]; check $? "each archive is <cache>/<owner>_<repo>/<sha>.tar.gz, the bytes the API served"
[ "$(find "$T/root/cache" -type f | wc -l)" = 3 ] && [ "$(find "$T/root/cache" -mindepth 1 -type d | wc -l)" = 3 ] && [ ! -e "$T/root/cache/actions_checkout/$A.tar.gz.new" ]; check $? "and nothing else is left in the cache (no partial file, no scratch directory)"
[ "$(stat -c %a "$T/root/cache/actions_checkout/$A.tar.gz")" = 644 ] && [ "$(stat -c %a "$T/root/cache/actions_checkout")" = 755 ]; check $? "files are 0644 and directories 0755: the runner only reads them"
grep -qx "https://api.github.com/repos/actions/checkout/tarball/$A" "$CURL_LOG" && [ "$(wc -l < "$CURL_LOG")" = 3 ]; check $? "each was fetched once, from the API's tarball URL the runner is given"
# The runner's own lookup and unpack (ActionManager.DownloadRepositoryActionAsync): name with / as _, then tar -xzf, one directory.
python3 -I - "$T/root/cache" actions/checkout "$A" << 'PY'
import os, subprocess, sys, tempfile
cache, name, sha = sys.argv[1:]
f = os.path.join(cache, name.replace("/", "_"), sha + ".tar.gz")
assert os.path.isfile(f), f
with tempfile.TemporaryDirectory() as d:
    subprocess.run(["tar", "-xzf", f, "-C", d], check=True)
    dirs = [e for e in os.listdir(d)]
    assert len(dirs) == 1 and os.path.isfile(os.path.join(d, dirs[0], "action.yml")), dirs
PY
check $? "and the runner's lookup finds it and its unpack gives the one directory with the action's files"
grep -qxF 'ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/opt/actionarchivecache' "$T/root/etc/environment" && [ "$(grep -c ACTIONS_RUNNER "$T/root/etc/environment")" = 1 ] && grep -qx 'ACCEPT_EULA=Y' "$T/root/etc/environment" && grep -qx 'PATH=/usr/bin' "$T/root/etc/environment"
check $? "the variable is set once in the environment file, beside what was there"
cmp -s "$T/root/list" "$T/root/keep/list"; check $? "and the list is kept in the image for the proof to check the machine against"
grep -qF "actions: 3 archives in " <<< "$OUT" && grep -qF "(3 fetched, 0 already in the image)" <<< "$OUT"; check $? "(the step says how many it fetched)"

# --- the variable
ENVTEXT=$'A=1\nACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/opt/actionarchivecache\nB=2\n' run "$LIST"
[ "$(cat "$T/root/etc/environment")" = $'A=1\nACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/opt/actionarchivecache\nB=2' ] && grep -qF "already sets" <<< "$OUT"; check $? "a file that already sets it is left as it is"
ENVTEXT=$'A=1\nACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/somewhere/else\n' run "$LIST"
[ "$(grep -c '^ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=' "$T/root/etc/environment")" = 1 ] && grep -qxF 'ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/opt/actionarchivecache' "$T/root/etc/environment" && grep -qx 'A=1' "$T/root/etc/environment"; check $? "a file that sets it to another directory is corrected, once"

# --- archives the image already holds
ENVTEXT= run "$LIST" # fresh root; then run again over the same cache
OUT2=$(ACTIONS_CACHE=$T/root/cache ACTIONS_LIST=$T/root/list ACTIONS_ENVFILE=$T/root/etc/environment ACTIONS_KEEP=$T/root/keep/list bash "$S" 2>&1); RC2=$?
[ $RC2 = 0 ] && grep -qF "(0 fetched, 3 already in the image)" <<< "$OUT2" && [ "$(wc -l < "$CURL_LOG")" = 3 ]; check $? "a second run finds all three in the cache, checks them and fetches nothing"
: > "$CURL_LOG"; printf 'torn' > "$T/root/cache/oven-sh_setup-bun/$B.tar.gz"
OUT2=$(ACTIONS_CACHE=$T/root/cache ACTIONS_LIST=$T/root/list ACTIONS_ENVFILE=$T/root/etc/environment ACTIONS_KEEP=$T/root/keep/list bash "$S" 2>&1); RC2=$?
[ $RC2 = 0 ] && [ "$(wc -l < "$CURL_LOG")" = 1 ] && cmp -s "$T/root/cache/oven-sh_setup-bun/$B.tar.gz" "$FIX/oven-sh_setup-bun/$B" && grep -qF "in the image but unusable (not a gzip file)" <<< "$OUT2"; check $? "an archive in the image that is torn is fetched again, and only that one"

# --- the build stops
fails() { local name=$1 want=$2 list=$3 ; run "$list"
  [ $RC != 0 ] && grep -qF -- "$want" <<< "$OUT"; check $? "$name"; }
fails "a pin GitHub does not serve (404) stops the build, naming it" "could not download actions/missing@$A" $'actions/checkout@'$A$'\nactions/missing@'$A$'\n'
[ ! -e "$T/root/cache/actions_missing" ]; check $? "and leaves no archive for it"
mk bad notgzip $A notgzip; fails "an answer that is not gzip (a rate-limit page) stops the build" "the archive of bad/notgzip@$A is bad: not a gzip file" $'bad/notgzip@'$A$'\n'
mk bad twodirs $A twodirs; fails "an archive of two top-level directories stops it: the runner would refuse it" "2 top-level directories, not one" $'bad/twodirs@'$A$'\n'
mk bad foreign $A foreign; fails "an archive of another commit stops it" "its pax header does not name commit $A" $'bad/foreign@'$A$'\n'
[ ! -e "$T/root/cache/bad_foreign/$A.tar.gz" ]; check $? "and a bad archive is not left in the cache"
fails "a list line that is a tag stops it" "list line 'actions/checkout@v4' is not owner/repo@<40 hex sha>" $'actions/checkout@v4\n'
fails "an empty list stops it" "the list holds no archive" $'# nothing\n'
exit $failed
