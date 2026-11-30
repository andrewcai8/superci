#!/bin/bash
# The release end to end with AWS and the listener's SSH stubbed (testdata/aws, testdata/ssh): from a commit of a
# main, release.sh and cache/deploy/release.sh (with the real cache/deploy/up.sh) succeed and leave verify-release.sh
# passing, and every refusal the release relies on refuses. Run by release_test.go; needs bash, git and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export FAKE_AWS=$T/aws FAKE_HOST=$T/host PATH=$here/testdata:$PATH
# parity.sh's machine answers with a superci job's real probe (testdata/parity-probe.txt) unless a case changes it.
# The action archive list's drift check reads megpt-mono at GitHub: not here (actions-drift_test.sh holds its cases).
export ACTIONS_DRIFT_SKIP='release test'
export SUPERCI_TEST=1 PARITY_SSH=$here/testdata/parity-ssh PARITY_PROBE=$T/probe.txt
cp "$here/testdata/parity-probe.txt" "$T/probe.txt"
mkdir -p "$FAKE_AWS" "$FAKE_HOST/usr/local/bin" "$FAKE_HOST/tmp"
printf '#!/bin/sh\nexit 0\n' > "$FAKE_HOST/usr/local/bin/superci-pull-sync"; chmod 755 "$FAKE_HOST/usr/local/bin/superci-pull-sync"
# The canary's install (canary-install.sh) on the fake host: under $FAKE_HOST (CANARY_ROOT), every package already there (rpm), and a systemd
# that logs each call, keeps each unit's state in $FAKE_HOST/systemd, and, when the observe service starts, stands for both canary units
# having run: it stamps the state's last observation and last tick with the time now (keeping the rest of the state). Starting the probe
# service runs the installed canaryd.py probe for real, over the fake aws and a gh that answers its version ($FAKE_HOST/no-gh: gh is missing).
mkdir -p "$T/bin"
cat > "$T/bin/systemctl" << 'SH'
#!/bin/bash
echo "$*" >> "$FAKE_HOST/systemctl.log"
S=$FAKE_HOST/systemd; mkdir -p "$S"
case "$1" in
  enable) shift; [ "$1" = --now ] && shift; for u; do echo active > "$S/$u"; done ;;
  start) [ "$2" = superci-canary-probe.service ] && { PATH="$FAKE_HOST/probe-bin:$PATH" CANARY_STATE=$FAKE_HOST/var/lib/superci-canary CANARY_STATE_S3= \
      python3 -B "$FAKE_HOST/opt/superci-canary/tools/gate/canaryd.py" probe > /dev/null || exit 1; }
    [ "$2" = superci-canary-observe.service ] && python3 -I -c '
import json, os, sys, time
p = sys.argv[1]
os.makedirs(os.path.dirname(p), exist_ok=True)
s = json.load(open(p)) if os.path.exists(p) else {"v": 1, "keys": {}, "outbox": [], "recent": []}
t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
s["jobs"], s["ticked"] = {"value": [], "updated_at": t, "at": t}, {"at": t, "done": t, "every": 900}
json.dump(s, open(p, "w"))
' "$FAKE_HOST/var/lib/superci-canary/state.json" ;;
  is-active) cat "$S/$2" 2> /dev/null || echo inactive ;;
esac
exit 0
SH
printf '#!/bin/sh\nexit 0\n' > "$T/bin/rpm"
printf '#!/bin/sh\necho "dnf $*" >> "$FAKE_HOST/systemctl.log"\n' > "$T/bin/dnf"
mkdir -p "$FAKE_HOST/probe-bin"
printf '#!/bin/sh\n[ -e "$FAKE_HOST/no-gh" ] && { echo "gh: command not found" >&2; exit 127; }\necho "gh version 2.62.0 (fake)"\n' > "$FAKE_HOST/probe-bin/gh"
chmod 755 "$T/bin/systemctl" "$T/bin/rpm" "$T/bin/dnf" "$FAKE_HOST/probe-bin/gh"
export PATH=$T/bin:$PATH CANARY_ROOT=$FAKE_HOST CANARY_PYTHON=$(command -v python3)
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
ok() { local name=$1; shift; out=$("$@" 2>&1); local rc=$?; check $rc "$name"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'; }
refuses() { local name=$1 want=$2; shift 2; out=$("$@" 2>&1); local rc=$?
  if [ $rc != 0 ] && grep -qF -- "$want" <<< "$out"; then check 0 "$name"; else check 1 "$name (rc $rc)"; echo "$out" | tail -5 | sed 's/^/      /'; fi; }

# A main of andrewcai8/superci holding this tree, reached through a local remote.
W=$T/work; mkdir -p "$W"; cp -r "$here/.." "$W/pull"
# This test main ships the routed override (deploy/override.routed.json): the checked-in deploy/override.json keeps no hibernated
# reserve while nothing routes to superci, and this suite's hibernated-pool legs need one to check.
cp "$W/pull/deploy/override.routed.json" "$W/pull/deploy/override.json"
# config.json pins our copies of the machine image by AMI id: this main pins two test copies, one per region, in place
# of the checked-in ones.
P1=ami-0aaaa1111bbbb2222 P2=ami-0cccc3333dddd4444
sed -i -E "s/(\"us-east-1\": )\"ami-[^\"]*\"/\1\"$P1\"/; s/(\"us-east-2\": )\"ami-[^\"]*\"/\1\"$P2\"/" "$W/pull/config.json"
[ "$(grep -c "\"$P1\"\|\"$P2\"" "$W/pull/config.json")" = 2 ] || { echo "FAIL  the test main's config.json does not pin the test copies"; exit 1; }
git -C "$W" init -q; git -C "$W" add -A pull; git -C "$W" -c user.name=t -c user.email=t@t commit -q -m tree
C=$(git -C "$W" rev-parse HEAD)
git init -q --bare "$T/origin.git"; git -C "$W" push -q "$T/origin.git" HEAD:refs/heads/main
git -C "$W" remote add origin https://github.com/andrewcai8/superci
git -C "$W" config "url.$T/origin.git.insteadOf" https://github.com/andrewcai8/superci
D=$W/pull/deploy

# A release directory as build.sh writes it, its programs standing in for the Go binaries and carrying the commit.
R=$T/release; mkdir -p "$R/listener/bin" "$R/listener/deploy" "$R/listener/config" "$R/cache/bin"
printf '#!/bin/sh\n# %s\ncase "$1" in -version) echo %s ;; -validate) cat > /dev/null; echo valid ;; esac\n' "$C" "$C" > "$R/listener/bin/superci-pull"
# The shim is the real one, built as build.sh builds it: a missing `revision` variable leaves the commit out of the
# binary, and manifest.sh then refuses the whole listener tree.
(cd "$here/.." && CGO_ENABLED=0 GOFLAGS=-buildvcs=false go build -trimpath -ldflags="-s -w -X main.revision=$C" -o "$R/listener/bin/superci-shim" ./shim) || { echo "FAIL  the shim does not build"; exit 1; }
[ "$("$R/listener/bin/superci-shim" -version)" = "$C" ]; check $? "superci-shim -version prints the commit it was built from"
for a in amd64 arm64; do printf '#!/bin/sh\necho %s\n' "$C" > "$R/cache/bin/pullcache-linux-$a"; done
printf 'bootstrap %s\n' "$C" > "$T/bootstrap"; (cd "$T" && python3 -I -m zipfile -c "$R/cache/bin/pullcache-lambda-arm64.zip" bootstrap)
chmod 755 "$R"/listener/bin/* "$R"/cache/bin/*
for f in superci-pull.service superci-pull-sync.service superci-pull-sync.timer superci-pull-health.service superci-pull-health.timer sync.sh health.sh cloudwatch-agent.json logrotate.conf \
  superci-canary.service superci-canary.timer superci-canary-observe.service superci-canary-observe.timer superci-canary-probe.service superci-canary-ready.service superci-canary-ready.timer canary-install.sh canary-aws-config; do
  cp "$W/pull/deploy/$f" "$R/listener/deploy/$f"
done
for f in tools/gate/canary.sh tools/gate/canaryd.py tools/gate/gate.py tools/gate/keymap.py tools/gate/readmodel.py tools/gate/keys.json tools/gate/coroute.json tools/gate/measure_only.json tools/gate/coroute.py tools/gate/ready.py tools/gate/stallrep.py tools/cost/costline.py tools/timeline/timeline.py tools/timeline/apptoken.py; do
  mkdir -p "$(dirname "$R/listener/$f")"; cp "$W/pull/$f" "$R/listener/$f"
done
cp "$W/pull/deploy/override.json" "$R/listener/config/config.json"
cp "$W/pull/cache/deploy/machine-up.sh" "$R/cache/bin/up.sh"
mkdir -p "$R/cache/bin/warm"; cp "$W/pull/readsets/superci-8cpu.list" "$R/cache/bin/warm/superci-8cpu.list"
printf '{"commit":"%s","built":"2026-11-25T00:00:00Z"}\n' "$C" > "$R/REVISION"

refuses "deploy/up.sh keeps the listener's template before a release" "keeps its boot until a release" "$D/up.sh" 203.0.113.7/32
grep -q create-launch-template-version "$FAKE_AWS/calls.log"; check $((1 - $?)) "and wrote no template version"
refuses "verify-release.sh fails with no release" "bin/RELEASE.json: missing" "$D/verify-release.sh" all

# The parity check (parity.sh) refuses a release whose machines would give a job another environment, before any upload.
sed 's/^umask .*/umask 0077/' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "release.sh refuses a release whose jobs would run under umask 077" "umask: 0077, Blacksmith's job has 0022" "$D/release.sh" "$R" "$here/testdata/ssh"
[ ! -e "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json" ]; check $? "and uploaded nothing"
grep -v '^cmd dpkg-deb$' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "release.sh refuses a release whose jobs lack a command Blacksmith's have" "cmd dpkg-deb: not on the job's PATH" "$D/release.sh" "$R" "$here/testdata/ssh"
sed 's/^tool node .*/tool node 20.19.0 \/usr\/local\/bin\/node/' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "release.sh refuses a release whose jobs have another major of a key tool" "tool node: 20.19.0, Blacksmith's job has 22" "$D/release.sh" "$R" "$here/testdata/ssh"
grep -v 'NOPASSWD' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "release.sh refuses a release whose jobs' sudo asks for a password" "sudo: the job lacks '(ALL : ALL) NOPASSWD: ALL'" "$D/release.sh" "$R" "$here/testdata/ssh"
sed 's/^ulimit -n .*/ulimit -n 1024/' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "release.sh refuses a release whose jobs may open fewer files" "ulimit -n: 1024, Blacksmith's job has 65536" "$D/release.sh" "$R" "$here/testdata/ssh"
sed 's/^gid .*/gid 0 root/' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "release.sh refuses a release whose jobs run in another group" "gid: 0 root, Blacksmith's job has 1001 runner" "$D/release.sh" "$R" "$here/testdata/ssh"
# Docker as megpt's jobs use it: the probe's docker lines (parity/probe.sh; deploy/parity_probe_test.sh holds the probe itself against a
# fake docker). Docker is off the critical path: under PARITY_DOCKER_REQUIRED=1 each failing check refuses the release with its name;
# by default the release goes ahead and records it (the "docker FAIL is reported and the release goes ahead" case below). The probe
# that answers as the fixture passes (above).
dockerfail() { sed "s|^docker $1 .*|docker $1 FAIL $2|" "$here/testdata/parity-probe.txt" > "$T/probe.txt"; }
dockerfail info "failed to connect to the docker API at unix:///var/run/docker.sock"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose jobs have no docker server" "docker info: FAILED: failed to connect to the docker API" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail no-sudo "runner cannot use the docker socket and only sudo can"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose jobs need sudo for docker" "docker no-sudo: FAILED: runner cannot use the docker socket and only sudo can" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail buildx "docker: 'buildx' is not a docker command"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose jobs have no buildx" "docker buildx: FAILED: docker: 'buildx' is not a docker command" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail build "ERROR: failed to solve"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose jobs cannot build an image" "docker build: FAILED: ERROR: failed to solve" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail pull "toomanyrequests: You have reached your pull rate limit"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose jobs cannot pull an image" "docker pull: FAILED: toomanyrequests" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail port "6379 is in use (a services: redis job publishes it): address already in use"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose port 6379 is held, as a services: redis job would find" "docker port: FAILED: 6379 is in use" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail service-healthy "not healthy after 45 s (it waits 45): starting"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose service container never becomes healthy" "docker service-healthy: FAILED: not healthy after 45 s" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail service-network "redis-cli -h redis ping from a second container: no answer"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose service container is not reachable from a second container" "docker service-network: FAILED: redis-cli -h redis ping from a second container" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail service-published "PING to localhost:6379: no answer"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose service container's published port does not answer" "docker service-published: FAILED: PING to localhost:6379" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
dockerfail cleanup "left behind: container superci-parity-1-redis"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a release whose docker checks leave a container behind" "docker cleanup: FAILED: left behind" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
# Every other difference stays fatal, with docker failing too and by default: docker's failure does not excuse it.
dockerfail pull "toomanyrequests: You have reached your pull rate limit"; sed -i 's/^umask .*/umask 0077/' "$T/probe.txt"
refuses "release.sh still refuses a release whose jobs run under umask 077, though docker's failure is only reported" "umask: 0077, Blacksmith's job has 0022" "$D/release.sh" "$R" "$here/testdata/ssh"
refuses "and prints docker's summary beside it" "docker parity: FAIL (pull)" "$D/release.sh" "$R" "$here/testdata/ssh"
grep -v '^docker ' "$here/testdata/parity-probe.txt" > "$T/probe.txt"
refuses "with PARITY_DOCKER_REQUIRED=1 release.sh refuses a probe that ran no docker check" "docker info: the probe printed no such check" env PARITY_DOCKER_REQUIRED=1 "$D/release.sh" "$R" "$here/testdata/ssh"
[ ! -e "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json" ]; check $? "and uploaded nothing"
cp "$here/testdata/parity-probe.txt" "$T/probe.txt"
# Each region's copy is tagged with the RunsOn build it was made from: copies of two builds would give jobs two images.
printf '243891825325\tavailable\t%s\t20261120075252\n' "$P1" > "$FAKE_AWS/images-us-east-1"
printf '243891825325\tavailable\t%s\t20261125104805\n' "$P2" > "$FAKE_AWS/images-us-east-2"
refuses "release.sh refuses a release whose regions' pins are copies of two builds" "jobs would run on two images" "$D/release.sh" "$R" "$here/testdata/ssh"
rm "$FAKE_AWS/images-us-east-1" "$FAKE_AWS/images-us-east-2"
# The pin is the image the machine boots, exactly: its id, in the account's own copy, and not a build EC2 lists by name.
touch "$FAKE_AWS/fail-terminate-once"; : > "$FAKE_AWS/calls.log"
out=$("$D/parity.sh" "$C" 2>&1); grep -qF "from $C: boot.sh, hydrate-stop.sh, the regions (config.json), the image (config.json's pin)" <<< "$out" &&
  grep -qF "parity: booting $P1 (the pin of $C's config.json for us-east-1, our copy of build 20261120075252" <<< "$out" && grep -qF "parity: PASS: a job on $P1" <<< "$out"
check $? "parity.sh boots the pinned image and passes a job environment that is Blacksmith's"
grep -qE -- "run-instances .*--image-id $P1( |$)" "$FAKE_AWS/calls.log"; check $? "and the machine it boots is exactly the pinned id"
! grep -q -- '--owners\|--filters Name=name\|135269210855' "$FAKE_AWS/calls.log"; check $? "and no image was looked up by name or owner, where a newer build could be found"
[ "$(grep -c 'ec2 terminate-instances .*i-0parity' "$FAKE_AWS/calls.log")" = 2 ] && grep -qF "parity: terminated i-0parity" <<< "$out"
check $? "and terminates its machine, trying again when the first terminate fails"
# The user data EC2 is given: boot.sh up to the job's branch and the probe, gzipped as the listener's launch template
# holds it (encodeUserData), under EC2's 16384 bytes.
python3 -I - "$FAKE_AWS/user-data" "$(cat "$FAKE_AWS/user-data.scheme")" << 'PY2'
import gzip, sys
data, scheme = open(sys.argv[1], "rb").read(), sys.argv[2]
text = gzip.decompress(data).decode() if data[:2] == b"\x1f\x8b" else ""
sys.exit(0 if scheme == "fileb" and len(data) < 16384 and text.startswith("#!/bin/bash") and "agent.py --probe" in text and "@MODE@" not in text else 1)
PY2
check $? "parity.sh gives its machine the rendered boot.sh gzipped, as raw bytes, under EC2's 16384"
# The image's sshd takes no EC2 Instance Connect key (Nov 28: "Permission denied (publickey)" after a push that answered
# true): the user data puts this run's public key on a user of the check's own, and no key is pushed.
python3 -I - "$FAKE_AWS/user-data" "$FAKE_AWS/calls.log" << 'PY3'
import glob, gzip, sys
text = gzip.decompress(open(sys.argv[1], "rb").read()).decode()
calls = open(sys.argv[2]).read()
ok = ("useradd -m -s /bin/bash parity" in text and "/home/parity/.ssh/authorized_keys" in text and "ssh-ed25519 " in text
      and "parity ALL=(ALL) NOPASSWD:ALL" in text and "ec2-instance-connect" not in calls)
sys.exit(0 if ok else 1)
PY3
check $? "parity.sh's machine carries this run's key for its own user, and no Instance Connect key is pushed"
# The probe measures what a job sees, and a job starts after the warm is done and the hydration is stopped (boot.sh's wait on
# $HR/.warming, then superci-hydrate-stop.sh as the runner). Nov 29: a probe that ran during the warm saw `docker run` stall 17 to 30 s
# and reported a false docker FAIL. The user data's tail (what runs once the check says go) runs here against fakes: a sleep that ends
# the warm as time passing would, a sudo that logs the stop, and an agent.py that logs whether the warm was still on when it ran.
mkdir -p "$T/wm"
python3 -I - "$FAKE_AWS/user-data" "$T/wm/tail.sh" << 'PY4'
import gzip, sys
text = gzip.decompress(open(sys.argv[1], "rb").read()).decode()
i = text.index("# boot's shell runs the probe")
open(sys.argv[2], "w").write(text[i:])
PY4
mkdir -p "$T/wm/bin"
cat > "$T/wm/bin/sleep" << 'SH'
#!/bin/bash
echo "sleep $*" >> "$WM_LOG"; rm -f "$HR/.warming"
SH
cat > "$T/wm/bin/sudo" << 'SH'
#!/bin/bash
echo "sudo $* warming=$([ -e "$HR/.warming" ] && echo yes || echo no)" >> "$WM_LOG"
SH
chmod 755 "$T/wm/bin/sleep" "$T/wm/bin/sudo"
# warm <case> <uptime seconds>: runs the tail with the warm on, in a directory standing for /run/superci-parity.
warm() {
  local c=$T/wm/$1
  mkdir -p "$c/p" "$c/hr"; : > "$c/p/go"; : > "$c/hr/.warming"
  printf 'import os, sys\nopen(os.environ["WM_LOG"], "a").write("probe %%s warming=%%s\\n" %% (sys.argv[1], os.path.exists(os.environ["HR"] + "/.warming")))\n' > "$c/p/agent.py"
  sed "s#/run/superci-parity#$c/p#" "$T/wm/tail.sh" > "$c/tail.sh"
  env -u BASH_ENV PATH="$T/wm/bin:$PATH" HR="$c/hr" WM_LOG="$c/log" bash -c "uptime_s() { echo $2; }; . $c/tail.sh" > /dev/null 2>&1
}
warm done-warm 10
[ "$(grep -c . "$T/wm/done-warm/log")" = 3 ] && sed -n 1p "$T/wm/done-warm/log" | grep -q '^sleep ' &&
  sed -n 2p "$T/wm/done-warm/log" | grep -qx 'sudo -u runner /home/runner/superci-hydrate-stop.sh warming=no' &&
  sed -n 3p "$T/wm/done-warm/log" | grep -qx "probe --probe warming=False"
check $? "parity.sh's machine waits for the warm, stops the hydration as the runner, and only then runs the probe"
[ -e "$T/wm/done-warm/log" ] || echo "      the tail ran nothing"
warm capped 300
! grep -q '^sleep' "$T/wm/capped/log" && sed -n 1p "$T/wm/capped/log" | grep -q '^sudo -u runner /home/runner/superci-hydrate-stop.sh' && sed -n 2p "$T/wm/capped/log" | grep -q '^probe '
check $? "and a warm still on at 300 s of uptime is not waited for, as boot.sh's cap: the hydration is stopped and the probe runs"
# A machine that stops answering ends the check within its bound, and the machine is terminated.
: > "$FAKE_AWS/calls.log"; t0=$(date +%s)
PARITY_SSH_HANG=1 PARITY_TIMEOUT=3 timeout 60 "$D/parity.sh" "$C" > "$T/hang.out" 2>&1; rc=$?
[ $rc = 1 ] && [ $(( $(date +%s) - t0 )) -lt 30 ] && grep -qF "parity: FAIL: the machine phase did not finish in 3 s" "$T/hang.out" && grep -q 'ec2 terminate-instances .*i-0parity' "$FAKE_AWS/calls.log"
check $? "parity.sh ends within its bound when its ssh never returns, and terminates the machine"; [ $rc = 1 ] || tail -5 "$T/hang.out" | sed 's/^/      /'
# A dropped connection (ssh exit 255) to the machine is retried, as the transport and not the machine; any other exit is not.
# pcase <name> <env...>: a full parity.sh run whose fake ssh keeps its machine's state in $T/ps/<name> (testdata/parity-ssh).
pcase() {
  local name=$1; shift; mkdir -p "$T/ps/$name/run"; : > "$FAKE_AWS/calls.log"
  env PARITY_SSH_STATE="$T/ps/$name" PARITY_RETRY_PAUSE=0.1 PARITY_TIMEOUT=60 "$@" timeout 120 "$D/parity.sh" "$C" > "$T/ps/$name.out" 2>&1; PRC=$?
  PN=$T/ps/$name
}
pcase drop-once PARITY_SSH_PUT_DROP=255
[ $PRC = 0 ] && grep -q '^parity: PASS' "$PN.out" && [ "$(wc -l < "$PN/calls.put")" = 2 ] && [ "$(wc -l < "$PN/extracts")" = 1 ] && [ -e "$PN/run/go" ]
check $? "parity.sh puts the probe again when the first ssh to its machine drops (exit 255), and extracts it once"; [ $PRC = 0 ] || tail -5 "$PN.out" | sed 's/^/      /'
pcase drop-after-go PARITY_SSH_PUT_DROP=after-go
[ $PRC = 0 ] && grep -q '^parity: PASS' "$PN.out" && [ "$(wc -l < "$PN/calls.put")" = 2 ] && [ "$(wc -l < "$PN/extracts")" = 1 ]
check $? "and a connection that drops after go was written does not extract the probe again under the running probe"; [ $PRC = 0 ] || tail -5 "$PN.out" | sed 's/^/      /'
pcase put-exit-7 PARITY_SSH_PUT_FAIL=7
[ $PRC = 1 ] && grep -q 'parity: FAIL: the machine phase failed (exit 7, at: putting the probe' "$PN.out" && [ "$(wc -l < "$PN/calls.put")" = 1 ]
check $? "a put that fails with another exit than 255 fails the check at once, without a retry"; [ $PRC = 1 ] || tail -5 "$PN.out" | sed 's/^/      /'
pcase put-255-always PARITY_SSH_PUT_FAIL=255
[ $PRC = 1 ] && grep -q 'parity: FAIL: the machine phase failed (exit 255, at: putting the probe' "$PN.out" && [ "$(wc -l < "$PN/calls.put")" = 6 ]
check $? "a put whose connection never comes back is tried 6 times (the first and 5 retries) and then fails the check"; [ $PRC = 1 ] || tail -5 "$PN.out" | sed 's/^/      /'
pcase read-drop PARITY_SSH_READ_DROP=1
[ $PRC = 0 ] && grep -q '^parity: PASS' "$PN.out" && [ "$(wc -l < "$PN/calls.read")" = 2 ]
check $? "and the reads of the probe's output are retried the same way"; [ $PRC = 0 ] || tail -5 "$PN.out" | sed 's/^/      /'
pcase read-partial PARITY_SSH_READ_DROP=partial
[ $PRC = 0 ] && grep -q '^parity: PASS' "$PN.out"
check $? "a read of the probe that drops after part of its output keeps only the retried copy and passes"; [ $PRC = 0 ] || tail -5 "$PN.out" | sed 's/^/      /'
pcase rc-after PARITY_SSH_RC_DROP=after
[ $PRC = 0 ] && grep -q '^parity: PASS' "$PN.out"
check $? "an rc read that drops after printing 0 keeps only the retried 0 and passes"; [ $PRC = 0 ] || tail -5 "$PN.out" | sed 's/^/      /'
[ "$("$D/parity.sh" --pins)" = "$(printf 'us-east-1 %s\nus-east-2 %s' "$P1" "$P2")" ]; check $? "parity.sh reads the pins from config.json"
"$here/parity.sh" --pins | grep -qE '^us-east-1 ami-[0-9a-f]{17}$' && "$here/parity.sh" --pins | grep -qE '^us-east-2 ami-[0-9a-f]{17}$' && [ "$("$here/parity.sh" --pins | wc -l)" = 2 ]
check $? "(and the checked-in config.json pins one image for each of its two regions)"
# Fail closed: a pin that is missing, not available or not ours is refused, and nothing is booted or uploaded.
refuse_pin() { # name, the images-us-east-1 file's content (empty: EC2 does not know the id), and what the refusal says
  local name=$1 row=$2 want=$3
  : > "$FAKE_AWS/calls.log"; printf '%s' "$row" > "$FAKE_AWS/images-us-east-1"
  refuses "$name" "$want" "$D/release.sh" "$R" "$here/testdata/ssh"
  ! grep -q 'run-instances' "$FAKE_AWS/calls.log"; check $? "and booted no machine"
  [ ! -e "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json" ]; check $? "and uploaded nothing"
  rm "$FAKE_AWS/images-us-east-1"
}
refuse_pin "release.sh refuses a pin EC2 no longer lists" "" "the pinned image $P1 in us-east-1: EC2 does not list it"
refuse_pin "release.sh refuses a pin that is another account's (RunsOn's own build)" "$(printf '135269210855\tavailable\t%s\t20261120075252\n' "$P1")" "owned by 135269210855, not 243891825325"
refuse_pin "release.sh refuses a pin that is not available" "$(printf '243891825325\tpending\t%s\t20261120075252\n' "$P1")" "is pending, not available"
refuse_pin "release.sh refuses a copy with no build tag" "$(printf '243891825325\tavailable\t%s\tNone\n' "$P1")" "has no superci-pull-image tag"
# A placeholder pin: a commit whose config.json still holds one cannot be released.
sed -i "s/$P1/ami-REPLACE-us-east-1/" "$W/pull/config.json"; git -C "$W" -c user.name=t -c user.email=t@t commit -q -am placeholder; PH=$(git -C "$W" rev-parse HEAD); git -C "$W" reset -q --hard "$C"
: > "$FAKE_AWS/calls.log"
refuses "parity.sh refuses a commit whose config.json still pins a placeholder image" "ami-REPLACE-us-east-1" "$D/parity.sh" "$PH"
! grep -q 'run-instances\|describe-images' "$FAKE_AWS/calls.log"; check $? "and asked EC2 nothing"
# The launch templates (templates.sh): a machine that is lost must be replaceable, so every template names an image EC2
# has (Nov 28: both identity hosts' templates named a deleted RunsOn image). The world is templates-<region>.json of the fake aws.
cat > "$T/world.py" << 'PY2'
import json, os, sys
root, p1, p2, mode = os.environ["FAKE_AWS"], sys.argv[1], sys.argv[2], sys.argv[3]
AL, GONE = "ami-0358f644d7299878d", "ami-0178d4ab7f659a2cc"
def tags(*extra):
    return dict({"purpose": "superci-pull"}, **dict(extra))
def lt(name, pin, *tg, versions=None, default=1):
    v = versions or {"1": pin}
    return {"id": "lt-" + name, "name": name, "tags": tags(*tg), "default": default, "latest": max(int(n) for n in v), "versions": v}
def H(name, pin, **kw):
    """A hibernated pool's template: one version on the pin, hibernation configured and an encrypted root (the data hib.go makes)."""
    return {"id": "lt-" + name, "name": name, "tags": tags(("superci-pull-deployment", "superci-pull"), ("superci-pull-mode", "dispatch")),
            "default": 1, "latest": 1, "versions": {"1": dict({"image": pin}, **kw)}}
HIBS = {"superci-4cpu": ["m8azn.xlarge", "m8a.xlarge", "r8a.xlarge", "m7a.xlarge", "r7a.xlarge"],
        "superci-8cpu": ["m8a.2xlarge", "r8a.2xlarge", "m7a.2xlarge", "r7a.2xlarge", "m8i.2xlarge", "r8i.2xlarge"]}
def hibs():
    """The hibernated pool's templates of deploy/override.json, as the listener makes them in each region (the live set)."""
    for r, pin in (("us-east-1", p1), ("us-east-2", p2)):
        for s, ts in HIBS.items():
            for t in ts:
                w[r]["templates"].append(H("superci-pull-%s-hib-%s" % (s, t), pin))
if mode == "clean":
    w = {"us-east-1": {"templates": [
            lt("superci-pull-identity-us-east-1a", p1, ("superci-pull-role", "identity")),
            lt("superci-pull-identity-us-east-1b", p1, ("superci-pull-role", "identity")),
            lt("superci-pull-listener", AL, ("superci-pull-role", "listener"), versions={"1": AL, "2": AL}, default=2),
            lt("superci-pull-superci-2cpu", p1, ("superci-pull-deployment", "superci-pull"), versions={"1": p1, "2": p1}, default=2)],
          "asg": {"template": "lt-superci-pull-listener", "version": "$Default"},
          "images": {AL: {"OwnerId": "137112412989", "State": "available", "DeprecationTime": "2027-02-01T00:00:00.000Z"}}},
         "us-east-2": {"templates": [
            lt("superci-pull-identity-us-east-2a", p2, ("superci-pull-role", "identity")),
            lt("superci-pull-superci-2cpu", p2, ("superci-pull-deployment", "superci-pull"), versions={"1": p2, "2": p2}, default=2)]}}
    for r, x in w.items():
        json.dump(x, open(os.path.join(root, "templates-" + r + ".json"), "w"))
else:  # a statement over the worlds: w["us-east-1"] ...
    w = {r: json.load(open(os.path.join(root, "templates-" + r + ".json"))) for r in ("us-east-1", "us-east-2")}
    T = lambda r, name: next(t for t in w[r]["templates"] if t["name"] == name)
    exec(mode)
    for r, x in w.items():
        json.dump(x, open(os.path.join(root, "templates-" + r + ".json"), "w"))
PY2
W() { python3 -I "$T/world.py" "$P1" "$P2" "$1"; }
TC() { "$D/templates.sh" check "$@"; }
W clean
ok "templates.sh passes a clean set: identities, dispatch and the listener on images EC2 has" TC
out=$(TC 2>&1); grep -qF "ok    us-east-1 superci-pull-identity-us-east-1a v1 (\$Default): image $P1" <<< "$out" && grep -qF "ok    us-east-1 superci-pull-superci-2cpu v2 (\$Latest): image $P1" <<< "$out" &&
  grep -qF "ok    us-east-1 superci-pull-listener v2 (its group's \$Default): image ami-0358f644d7299878d" <<< "$out" && grep -qF "note  us-east-1 superci-pull-listener v2 (its group's \$Default): image ami-0358f644d7299878d DeprecationTime 2027-02-01T00:00:00.000Z" <<< "$out"
check $? "and says which version and image each check read, and the listener image's DeprecationTime"
W 'w["us-east-1"]["templates"].append({"id": "lt-plane", "name": "superci-82flwf4vz2os-138733726419-1795550317020", "tags": {"purpose": "superci-pull"}, "default": 1, "latest": 1, "versions": {"1": "ami-0gone"}}); w["us-east-1"]["templates"].append({"id": "lt-dev", "name": "superci-pull-timeline-superci-2cpu", "tags": {"purpose": "superci-pull", "superci-pull-deployment": "superci-pull-timeline"}, "default": 1, "latest": 1, "versions": {"1": "ami-0gone"}})'
ok "templates.sh leaves superci's own plane's template and another deployment's alone" TC
W clean
# Each rule, on the identity templates (the ones release.sh checks before any upload).
rule() { # name, the world's change, what templates.sh says; release.sh refuses with the same and uploads nothing
  local name=$1 change=$2 want=$3
  W clean; W "$change"; : > "$FAKE_AWS/calls.log"
  refuses "templates.sh refuses $name" "$want" TC
  refuses "release.sh refuses $name" "$want" "$D/release.sh" "$R" "$here/testdata/ssh"
  [ ! -e "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json" ] && ! grep -q 's3 cp .*s3://superci-pull-243891825325' "$FAKE_AWS/calls.log"; check $? "and uploaded nothing"
}
rule "an identity template whose default names an image EC2 no longer lists (RunsOn deregistered it)" \
  'T("us-east-1", "superci-pull-identity-us-east-1a")["versions"]["1"] = "ami-0178d4ab7f659a2cc"; w["us-east-1"]["images"]["ami-0178d4ab7f659a2cc"] = None' \
  "us-east-1 superci-pull-identity-us-east-1a v1 (\$Default): image ami-0178d4ab7f659a2cc does not exist (EC2 does not list it)"
rule "an identity template that names the pin, which EC2 no longer lists" \
  'w["us-east-1"]["images"]["'$P1'"] = None' \
  "us-east-1 superci-pull-identity-us-east-1a v1 (\$Default): image $P1 does not exist (EC2 does not list it)"
rule "an identity template whose image is another account's" \
  'w["us-east-2"]["images"] = {"'$P2'": {"OwnerId": "135269210855", "State": "available"}}' \
  "us-east-2 superci-pull-identity-us-east-2a v1 (\$Default): image $P2 is owned by 135269210855, not 243891825325"
rule "an identity template whose image is not available" \
  'w["us-east-1"]["images"]["'$P1'"] = {"OwnerId": "243891825325", "State": "pending"}' \
  "image $P1 is pending, not available"
rule "an identity template on an image that is another account's, not the pin" \
  'T("us-east-1", "superci-pull-identity-us-east-1b")["versions"]["1"] = "ami-0bbbb5555cccc6666"; w["us-east-1"]["images"]["ami-0bbbb5555cccc6666"] = {"OwnerId": "135269210855", "State": "available"}' \
  "us-east-1 superci-pull-identity-us-east-1b v1 (\$Default): image ami-0bbbb5555cccc6666 is owned by 135269210855, not 243891825325"
rule "an identity template whose old version is usable but whose default is an image EC2 no longer lists" \
  'T("us-east-1", "superci-pull-identity-us-east-1a")["versions"] = {"1": "'$P1'", "2": "ami-0178d4ab7f659a2cc"}; T("us-east-1", "superci-pull-identity-us-east-1a")["latest"] = 2; T("us-east-1", "superci-pull-identity-us-east-1a")["default"] = 2; w["us-east-1"]["images"]["ami-0178d4ab7f659a2cc"] = None' \
  "us-east-1 superci-pull-identity-us-east-1a v2 (\$Default): image ami-0178d4ab7f659a2cc does not exist (EC2 does not list it)"
rule "a listener whose group launches an image EC2 no longer lists" \
  'w["us-east-1"]["images"]["ami-0358f644d7299878d"] = None' \
  "us-east-1 superci-pull-listener v2 (its group's \$Default): image ami-0358f644d7299878d does not exist"
rule "a listener whose group launches a version on a deprecated-and-gone image while \$Latest is fine" \
  'T("us-east-1", "superci-pull-listener")["versions"] = {"1": "ami-0old", "2": "ami-0358f644d7299878d"}; w["us-east-1"]["asg"]["version"] = "1"; w["us-east-1"]["images"]["ami-0old"] = None' \
  "us-east-1 superci-pull-listener v1 (its group's 1): image ami-0old does not exist"
# The dispatch templates: the listener launches $Latest and the version it makes is now the default, so both name the pin.
W clean; W 'T("us-east-1", "superci-pull-superci-2cpu")["versions"] = {"1": "ami-0178d4ab7f659a2cc", "2": "'$P1'"}; T("us-east-1", "superci-pull-superci-2cpu")["default"] = 1'
refuses "templates.sh refuses a dispatch template whose \$Default is not the pin" "us-east-1 superci-pull-superci-2cpu v1 (\$Default): names ami-0178d4ab7f659a2cc, not $P1" TC
ok "but not before an upload: --pre-upload leaves the dispatch templates to the listener this release starts" TC --pre-upload
W 'T("us-east-1", "superci-pull-superci-2cpu")["default"] = 2; T("us-east-2", "superci-pull-superci-2cpu")["versions"]["2"] = "ami-0bbbb5555cccc6666"'
refuses "templates.sh refuses a dispatch template whose \$Latest is not the pin" "us-east-2 superci-pull-superci-2cpu v2 (\$Latest): names ami-0bbbb5555cccc6666, not $P2" TC
W 'T("us-east-2", "superci-pull-superci-2cpu")["versions"]["2"] = "'$P2'"; w["us-east-2"]["images"] = {"'$P2'": None}'
refuses "templates.sh refuses a dispatch template on a pin EC2 does not list" "us-east-2 superci-pull-superci-2cpu v2 (\$Default): image $P2 does not exist" TC
# A retired template fails, with the line that deletes it, and is never deleted.
W clean; W 'w["us-east-1"]["templates"].append({"id": "lt-old96", "name": "superci-pull-superci-96cpu", "tags": {"purpose": "superci-pull"}, "default": 1, "latest": 1, "versions": {"1": "ami-0178d4ab7f659a2cc"}}); w["us-east-2"]["templates"].append({"id": "lt-odd", "name": "odd-name", "tags": {"purpose": "superci-pull"}, "default": 1, "latest": 1, "versions": {"1": "ami-0178d4ab7f659a2cc"}})'
: > "$FAKE_AWS/calls.log"
refuses "templates.sh fails a template no size, identity host or listener names, and prints its delete line" "aws --profile ci-runners ec2 delete-launch-template --region us-east-1 --launch-template-id lt-old96" TC
refuses "(by its tag too, when its name is another's)" "us-east-2 odd-name (lt-odd, default v1, latest v1) is retired" TC
! grep -q 'delete-launch-template' "$FAKE_AWS/calls.log"; check $? "and deleted nothing"
ok "a retired template is not checked before an upload: the release this check guards does not delete or wait on it" TC --pre-upload
W clean

# The hibernated pool's templates, <deployment>-<size>-hib-<type> (Nov 28: the release of #98 failed verify-release.sh on all ten
# live ones as retired, while the pool they launch was filling). A dispatch size of the merged config (config.json under
# deploy/override.json) with hibernated above 0 has one per type; each is checked as a dispatch template is, and by the data that
# makes it a hibernated pool's. A type that left its size is retired. A size whose pool is off keeps its templates for the next turn-on
# (templates.sh retire refuses them, because the size still launches the type), so check notes them and does not fail them.
HOV="$W/pull/deploy/override.json"
ovcommit() { # a python statement over o, the override's JSON: commits the override it makes, prints the commit; the work tree stays as it was
  python3 -I -c 'import json,sys; p=sys.argv[1]; o=json.load(open(p)); exec(sys.argv[2]); json.dump(o,open(p,"w"),indent=2)' "$HOV" "$1"
  git -C "$W" -c user.name=t -c user.email=t@t commit -q -am "override: $1"; git -C "$W" rev-parse HEAD; git -C "$W" reset -q --hard "$C"
}
[ "$(python3 -I -c 'import json,sys; o=json.load(open(sys.argv[1]))["sizes"]; print(o["superci-4cpu"]["hibernated"] > 0, o["superci-8cpu"]["hibernated"] > 0)' "$HOV")" = "True True" ]
check $? "(the test main's override, the routed one, keeps a hibernated pool for superci-4cpu and superci-8cpu)"
W clean; W 'hibs()'
ok "templates.sh passes the hibernated pool's templates of a size with hibernated above 0, every type of it, in both regions" TC
out=$(TC 2>&1)
grep -qF "ok    us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge v1 (\$Default): image $P1" <<< "$out" && grep -qF "ok    us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge v1 (\$Latest): image $P2" <<< "$out" &&
  grep -qF "ok    us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge v1 (\$Default): hibernation configured, root encrypted" <<< "$out" && ! grep -qF "retired" <<< "$out"
check $? "and says which image, hibernation and encryption each version was read with, and that none is retired"
ok "(--pre-upload leaves them to the listener this release starts, as it leaves the dispatch templates)" TC --pre-upload
W clean
out=$(TC 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "note  us-east-1 superci-pull-superci-4cpu-hib-m8azn.xlarge: no template yet (the listener makes it at its start" <<< "$out"
check $? "templates.sh passes a release that turns the pool on before the listener has made its templates, with a note for each"
OFF=$(ovcommit 'o["sizes"]["superci-4cpu"]["hibernated"] = 0'); W 'hibs()'
out=$(TC --pre-upload --commit "$C" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "launch templates ok: pre" <<< "$out"
check $? "templates.sh --pre-upload --commit of a commit that turns hibernation on passes with its hibernated templates already there"
W clean
out=$(TC --pre-upload --commit "$C" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "launch templates ok: pre" <<< "$out" && ! grep -q 'hib' <<< "$out"
check $? "and with none there"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
W 'hibs()'; W 'T("us-east-1", "superci-pull-superci-4cpu-hib-r8a.xlarge")["versions"]["1"]["hibernation"] = False'
ok "and passes before an upload even when a hibernated template would fail after the restart" TC --pre-upload --commit "$C"
refuses "(which the check after the restart refuses)" "us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge v1 (\$Default): HibernationOptions.Configured is not true" TC --commit "$C"
W clean; W 'hibs()'
# The pool turned off (the checked-in override while nothing routes to superci): its templates are kept for the next turn-on, as `retire`
# keeps them, so check notes each and passes. --commit reads the commit's override, not this checkout's.
: > "$FAKE_AWS/calls.log"
out=$(TC --commit "$OFF" 2>&1); rc=$?
[ $rc = 0 ] && ! grep -q '^FAIL' <<< "$out" && ! grep -qF "retired" <<< "$out" && [ "$(grep -c 'kept for the next turn-on of the pool' <<< "$out")" = 10 ] &&
  grep -qF "note  us-east-1 superci-pull-superci-4cpu-hib-m8azn.xlarge (lt-superci-pull-superci-4cpu-hib-m8azn.xlarge): kept for the next turn-on of the pool: its size superci-4cpu keeps no hibernated pool (hibernated 0 or not a dispatch size) but still launches m8azn.xlarge" <<< "$out" &&
  grep -qF "note  us-east-2 superci-pull-superci-4cpu-hib-r8a.xlarge (" <<< "$out" && ! grep -q "note  .*superci-8cpu-hib" <<< "$out" && grep -qF "ok    us-east-1 superci-pull-superci-8cpu-hib-m8a.2xlarge v1 (\$Default): image $P1" <<< "$out" &&
  grep -qF "launch templates ok: all" <<< "$out"
check $? "templates.sh --commit passes the hibernated templates of a size whose hibernated is 0 as a note each (kept for the next turn-on), and only that size's"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
ok "(the checkout's own override is still on, so the same templates pass without --commit)" TC
! grep -q 'delete-launch-template' "$FAKE_AWS/calls.log"; check $? "and deleted nothing"
ok "a kept hibernated template is not checked before an upload either" TC --pre-upload --commit "$OFF"
# A template of a type that left the size still fails there: only the types the size launches are kept.
W 'w["us-east-1"]["templates"].append(H("superci-pull-superci-4cpu-hib-r7i.xlarge", "'$P1'"))'
out=$(TC --commit "$OFF" 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "FAIL  us-east-1 superci-pull-superci-4cpu-hib-r7i.xlarge (lt-superci-pull-superci-4cpu-hib-r7i.xlarge, default v1, latest v1) is retired: r7i.xlarge is not one of the types of its size superci-4cpu; delete it by hand: aws --profile ci-runners ec2 delete-launch-template --region us-east-1 --launch-template-id lt-superci-pull-superci-4cpu-hib-r7i.xlarge" <<< "$out" &&
  [ "$(grep -c '^FAIL' <<< "$out")" = 1 ] && [ "$(grep -c 'kept for the next turn-on of the pool' <<< "$out")" = 10 ]
check $? "templates.sh --commit still fails a template of a type that left a size whose hibernated is 0, with its delete line, and keeps the rest as notes"; [ $rc != 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
W clean; W 'hibs()'
# A type that left its size (superci-8cpu's m8azn.3xlarge, for its instance-type trial): the template the old release made stays in EC2, and is
# retired, with its delete line, in both regions; the type that stays passes. The listener never deletes it, and no check here does.
W 'w["us-east-1"]["templates"].append(H("superci-pull-superci-8cpu-hib-m8azn.3xlarge", "'$P1'")); w["us-east-2"]["templates"].append(H("superci-pull-superci-8cpu-hib-m8azn.3xlarge", "'$P2'"))'
out=$(TC 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "FAIL  us-east-1 superci-pull-superci-8cpu-hib-m8azn.3xlarge (lt-superci-pull-superci-8cpu-hib-m8azn.3xlarge, default v1, latest v1) is retired: m8azn.3xlarge is not one of the types of its size superci-8cpu; delete it by hand: aws --profile ci-runners ec2 delete-launch-template --region us-east-1 --launch-template-id lt-superci-pull-superci-8cpu-hib-m8azn.3xlarge" <<< "$out" &&
  [ "$(grep -c '^FAIL' <<< "$out")" = 2 ] && grep -qF "ok    us-east-1 superci-pull-superci-8cpu-hib-m8a.2xlarge v1 (\$Default): image $P1" <<< "$out"
check $? "templates.sh retires a hibernated template of a type that left its size (2 regions, and the delete line), and passes the type that stays"; [ $rc != 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
W clean; W 'hibs()'
# Not a dispatch size's: a hib-named template of a size that is not a dispatch size (kept, as above), or one no size names.
NOD=$(ovcommit 'o["sizes"]["superci-8cpu"]["dispatch"] = False; o["sizes"]["superci-8cpu"]["hibernated"] = 0')
out=$(TC --commit "$NOD" 2>&1); rc=$?
[ $rc = 0 ] && ! grep -q '^FAIL' <<< "$out" && grep -qF "note  us-east-1 superci-pull-superci-8cpu-hib-m8a.2xlarge (lt-superci-pull-superci-8cpu-hib-m8a.2xlarge): kept for the next turn-on of the pool: its size superci-8cpu keeps no hibernated pool (hibernated 0 or not a dispatch size) but still launches m8a.2xlarge" <<< "$out"
check $? "templates.sh keeps, as a note, a hibernated template of a size that is not a dispatch size and still launches its type"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
W 'w["us-east-1"]["templates"].append(H("superci-pull-superci-96cpu-hib-m8a.xlarge", "'$P1'")); w["us-east-1"]["templates"].append(H("superci-pull-superci-4cpu-hib-", "'$P1'"))'
out=$(TC 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "superci-pull-superci-96cpu-hib-m8a.xlarge (lt-superci-pull-superci-96cpu-hib-m8a.xlarge, default v1, latest v1) is retired: no size of config.json" <<< "$out" &&
  grep -qF "superci-pull-superci-4cpu-hib- (lt-superci-pull-superci-4cpu-hib-, default v1, latest v1) is retired" <<< "$out" && [ "$(grep -c '^FAIL' <<< "$out")" = 2 ]
check $? "and a hib-named template of no size, or of no type, is retired"
W clean; W 'hibs()'
# What a hibernated template names and holds.
hrule() { # name, the world's change, what templates.sh says
  local name=$1 change=$2 want=$3
  W clean; W 'hibs()'; W "$change"
  refuses "templates.sh refuses $name" "$want" TC
}
hrule "a hibernated template whose \$Default names another image than the pin" \
  'T("us-east-1", "superci-pull-superci-4cpu-hib-r8a.xlarge")["versions"]["1"]["image"] = "ami-0bbbb5555cccc6666"' \
  "us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge v1 (\$Default): names ami-0bbbb5555cccc6666, not $P1"
hrule "a hibernated template whose \$Latest names another image than the pin" \
  't = T("us-east-2", "superci-pull-superci-8cpu-hib-m8a.2xlarge"); t["versions"]["2"] = {"image": "ami-0bbbb5555cccc6666"}; t["latest"] = 2' \
  "us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge v2 (\$Latest): names ami-0bbbb5555cccc6666, not $P2"
hrule "a hibernated template on the pin EC2 does not list" \
  'w["us-east-2"]["images"] = {"'$P2'": None}' \
  "us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge v1 (\$Default): image $P2 does not exist"
hrule "a hibernated template on a pin that is not ours" \
  'w["us-east-1"]["images"] = {"'$P1'": {"OwnerId": "135269210855", "State": "available"}}' \
  "us-east-1 superci-pull-superci-4cpu-hib-m8a.xlarge v1 (\$Default): image $P1 is owned by 135269210855, not 243891825325"
hrule "a hibernated template whose image is not available" \
  'w["us-east-1"]["images"] = {"'$P1'": {"OwnerId": "243891825325", "State": "pending"}}' \
  "us-east-1 superci-pull-superci-4cpu-hib-m8a.xlarge v1 (\$Default): image $P1 is pending, not available"
hrule "a hibernated template whose \$Default is not configured to hibernate" \
  'T("us-east-1", "superci-pull-superci-4cpu-hib-r8a.xlarge")["versions"]["1"]["hibernation"] = False' \
  "us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge v1 (\$Default): HibernationOptions.Configured is not true"
hrule "a hibernated template whose \$Latest is not configured to hibernate" \
  't = T("us-east-1", "superci-pull-superci-4cpu-hib-r8a.xlarge"); t["versions"]["2"] = {"image": "'$P1'", "hibernation": False}; t["latest"] = 2' \
  "us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge v2 (\$Latest): HibernationOptions.Configured is not true"
hrule "a hibernated template whose root is not encrypted" \
  'T("us-east-2", "superci-pull-superci-8cpu-hib-m8a.2xlarge")["versions"]["1"]["encrypted"] = False' \
  "us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge v1 (\$Default): its root is not encrypted"
# A set's own template carries no hibernation, and is not asked to.
W clean; W 'hibs()'
ok "(a size's own dispatch template needs no hibernation: superci-2cpu has none)" TC
W clean

# The release retires what a type change leaves behind (templates.sh retire, run by release.sh after the restart and before verify). The world is
# the checked-in config's own (superci-8cpu on m8a.2xlarge alone) plus the template the old release made for m8azn.3xlarge in each region.
RT() { "$D/templates.sh" retire "$@"; }
OLDM='[w[r]["templates"].append(H("superci-pull-superci-8cpu-hib-m8azn.3xlarge", pin)) for r, pin in (("us-east-1", p1), ("us-east-2", p2))]'
D8='[w[r]["templates"].append(lt("superci-pull-superci-8cpu", pin, ("superci-pull-deployment", "superci-pull"))) for r, pin in (("us-east-1", p1), ("us-east-2", p2))]'
inworld() { # region, template name: whether the fake EC2 holds a template of that name
  python3 -I -c 'import json,sys; sys.exit(0 if any(t["name"] == sys.argv[3] for t in json.load(open(sys.argv[1] + "/templates-" + sys.argv[2] + ".json"))["templates"]) else 1)' "$FAKE_AWS" "$1" "$2"; }
deletes() { grep -c 'ec2 delete-launch-template' "$FAKE_AWS/calls.log"; }
OLDN=superci-pull-superci-8cpu-hib-m8azn.3xlarge
W clean; W 'hibs()'; W "$OLDM"; W "$D8"
: > "$FAKE_AWS/calls.log"
out=$(RT --commit "$C" --dry-run 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "would delete  us-east-1 $OLDN (lt-$OLDN): m8azn.3xlarge is not one of the types of its size superci-8cpu" <<< "$out" && grep -qF "would delete  us-east-2 $OLDN (lt-$OLDN)" <<< "$out" &&
  [ "$(grep -c '^would delete' <<< "$out")" = 2 ] && ! grep -q '^refused' <<< "$out" && [ "$(deletes)" = 0 ] && inworld us-east-1 $OLDN && inworld us-east-2 $OLDN
check $? "templates.sh retire --dry-run says it would delete the retired m8azn.3xlarge template in both regions, and deletes nothing"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
: > "$FAKE_AWS/calls.log"
out=$(RT --commit "$C" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "deleted  us-east-1 $OLDN (lt-$OLDN)" <<< "$out" && grep -qF "deleted  us-east-2 $OLDN (lt-$OLDN)" <<< "$out" && [ "$(deletes)" = 2 ] &&
  grep -qF "ec2 delete-launch-template --region us-east-1 --launch-template-id lt-$OLDN" "$FAKE_AWS/calls.log" && grep -qF "ec2 delete-launch-template --region us-east-2 --launch-template-id lt-$OLDN" "$FAKE_AWS/calls.log" &&
  ! inworld us-east-1 $OLDN && ! inworld us-east-2 $OLDN && grep -qF "retire: 2 deleted, 0 refused" <<< "$out" &&
  [ -z "$(grep 'ec2 delete-launch-template' "$FAKE_AWS/calls.log" | grep -v "lt-$OLDN")" ] && inworld us-east-1 superci-pull-superci-8cpu-hib-m8a.2xlarge && inworld us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge
check $? "templates.sh retire deletes a retired template, superci-8cpu's hib-m8azn.3xlarge after the type change, in both regions, and logs each delete; every delete names it, and the current type's hib-m8a.2xlarge (with the shipped override: no hibernated_types) stays"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
live=0
for r in us-east-1 us-east-2; do
  for n in superci-pull-superci-8cpu-hib-m8a.2xlarge superci-pull-superci-8cpu superci-pull-superci-4cpu-hib-m8azn.xlarge superci-pull-superci-4cpu-hib-r8a.xlarge superci-pull-superci-2cpu; do
    inworld $r $n || { live=1; echo "      $r $n is gone"; }
  done
done
inworld us-east-1 superci-pull-identity-us-east-1a && inworld us-east-1 superci-pull-listener || live=1
check $live "and touched no live template: the set's current hib-m8a.2xlarge and its running template, another set's, the identity hosts' and the listener's"
: > "$FAKE_AWS/calls.log"
out=$(RT --commit "$C" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "retire: 0 deleted, 0 refused" <<< "$out" && [ "$(deletes)" = 0 ]
check $? "and a second retire has nothing to delete"
# What it refuses: outside the prefix, no set of the config, a type the set still launches (the pool turned off keeps its templates; --commit reads that commit's config).
W clean; W 'hibs()'; W "$OLDM"; W "$D8"
W 'w["us-east-1"]["templates"].append({"id": "lt-odd", "name": "odd-name", "tags": {"purpose": "superci-pull"}, "default": 1, "latest": 1, "versions": {"1": "ami-0178d4ab7f659a2cc"}}); w["us-east-1"]["templates"].append(H("superci-pull-superci-96cpu-hib-m8a.xlarge", "'$P1'")); w["us-east-1"]["templates"].append(H("superci-pull-superci-4cpu-hib-", "'$P1'")); w["us-east-1"]["templates"].append({"id": "lt-old96", "name": "superci-pull-superci-96cpu", "tags": {"purpose": "superci-pull"}, "default": 1, "latest": 1, "versions": {"1": "ami-0178d4ab7f659a2cc"}})'
: > "$FAKE_AWS/calls.log"
out=$(RT --commit "$OFF" 2>&1); rc=$?
[ $rc = 0 ] && [ "$(deletes)" = 2 ] && grep -qF "deleted  us-east-1 $OLDN" <<< "$out" && grep -qF "deleted  us-east-2 $OLDN" <<< "$out" &&
  grep -qF "refused  us-east-1 odd-name (lt-odd): its name does not start with superci-pull-" <<< "$out" &&
  grep -qF "refused  us-east-1 superci-pull-superci-96cpu-hib-m8a.xlarge (lt-superci-pull-superci-96cpu-hib-m8a.xlarge): its name is not superci-pull-<size>-hib-<type> of a size of this release's config" <<< "$out" &&
  grep -qF "refused  us-east-1 superci-pull-superci-96cpu (lt-old96): its name is not superci-pull-<size>-hib-<type> of a size of this release's config" <<< "$out" &&
  grep -qF "refused  us-east-1 superci-pull-superci-4cpu-hib- (lt-superci-pull-superci-4cpu-hib-): its name is not" <<< "$out" &&
  grep -qF "refused  us-east-1 superci-pull-superci-4cpu-hib-r8a.xlarge (lt-superci-pull-superci-4cpu-hib-r8a.xlarge): r8a.xlarge is a type its size superci-4cpu still launches" <<< "$out" &&
  grep -qF "refused  us-east-2 superci-pull-superci-4cpu-hib-m8azn.xlarge (lt-superci-pull-superci-4cpu-hib-m8azn.xlarge): m8azn.xlarge is a type its size superci-4cpu still launches" <<< "$out" &&
  grep -qF "retire: 2 deleted, 14 refused" <<< "$out"
check $? "templates.sh retire refuses a name outside superci-pull-, a name no set of the config owns, and a template of a type its set still launches (a pool turned off), and deletes only the old type's"; [ $rc = 0 ] || echo "$out" | tail -12 | sed 's/^/      /'
refused_alive=0
for n in odd-name superci-pull-superci-96cpu-hib-m8a.xlarge superci-pull-superci-96cpu superci-pull-superci-4cpu-hib- superci-pull-superci-4cpu-hib-r8a.xlarge superci-pull-superci-4cpu-hib-m8azn.xlarge superci-pull-superci-4cpu-hib-m8a.xlarge; do
  inworld us-east-1 $n || { refused_alive=1; echo "      us-east-1 $n is gone"; }
done
check $refused_alive "and each refused template is still there"
# The name is read again before the delete: a template that is not what was listed is refused.
W clean; W 'hibs()'; W "$OLDM"
: > "$FAKE_AWS/calls.log"; touch "$FAKE_AWS/reread-rename"
out=$(RT --commit "$C" 2>&1); rc=$?; rm "$FAKE_AWS/reread-rename"
[ $rc = 0 ] && [ "$(deletes)" = 0 ] && grep -qF "refused  us-east-1 $OLDN (lt-$OLDN): it is now $OLDN-renamed (lt-$OLDN), not what was listed" <<< "$out" && inworld us-east-1 $OLDN
check $? "templates.sh retire reads each template's id and name again and refuses one that is not what was listed"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
# A delete EC2 refuses leaves the template, fails the step, and says the line to run by hand.
: > "$FAKE_AWS/calls.log"; touch "$FAKE_AWS/fail-delete"
out=$(RT --commit "$C" 2>&1); rc=$?; rm "$FAKE_AWS/fail-delete"
[ $rc != 0 ] && grep -qF "FAIL  us-east-1 $OLDN (lt-$OLDN): delete-launch-template failed; delete it by hand: aws --profile ci-runners ec2 delete-launch-template --region us-east-1 --launch-template-id lt-$OLDN" <<< "$out" && inworld us-east-1 $OLDN
check $? "and a delete that fails leaves the template, exits 1, and prints the line to run by hand"
# retire judges by the released commit's own config and never by this checkout's: with no commit, one that cannot be read, or one from before the pin
# it refuses before any delete (exit 1, a line naming why), though this checkout's config would have retired the template.
python3 -I -c 'import json,sys; p=sys.argv[1]; c=json.load(open(p)); del c["image"]; json.dump(c, open(p, "w"), indent=2)' "$W/pull/config.json"
git -C "$W" -c user.name=t -c user.email=t@t commit -q -am "no pin"; NOPIN=$(git -C "$W" rev-parse HEAD); git -C "$W" reset -q --hard "$C"
norefuse=0
for case in "no --commit|no --commit: retire deletes only by the released commit's own config.json and override.json, never this checkout's|" \
            "an unreadable commit|0000000000000000000000000000000000000000 has no readable pull/config.json: retire will not judge by this checkout's|--commit 0000000000000000000000000000000000000000" \
            "a commit from before the pin|$NOPIN is from before the pin (no image in its pull/config.json)|--commit $NOPIN"; do
  IFS='|' read -r name want args <<< "$case"
  : > "$FAKE_AWS/calls.log"
  out=$(RT $args 2>&1); rc=$?
  if [ $rc = 1 ] && [ "$(deletes)" = 0 ] && grep -qF "refusing: retire deletes nothing: $want" <<< "$out" && ! grep -q '^deleted\|^would delete' <<< "$out" && inworld us-east-1 $OLDN && inworld us-east-2 $OLDN; then echo "ok    templates.sh retire with $name refuses, exits 1, makes no delete call and leaves the template"
  else echo "FAIL  templates.sh retire with $name refuses, exits 1, makes no delete call and leaves the template (rc $rc)"; echo "$out" | tail -4 | sed 's/^/      /'; failed=1; fi
done
usage_rc=0; "$D/templates.sh" retire --pre-upload > /dev/null 2>&1 || usage_rc=$?; dry_rc=0; "$D/templates.sh" check --dry-run > /dev/null 2>&1 || dry_rc=$?
[ "$usage_rc" = 2 ] && [ "$dry_rc" = 2 ]; check $? "(--pre-upload is for check and --dry-run for retire: either on the other is a usage error)"
W clean

# The dispatch templates are the listener's to make: a release whose pin is new finds them on the old image, uploads, and
# its restart makes them (the fake aws has no listener, so verify-release.sh's last check fails here, after the upload).
W 'T("us-east-1", "superci-pull-superci-2cpu")["versions"] = {"1": "ami-0178d4ab7f659a2cc", "2": "'$P1'"}; T("us-east-1", "superci-pull-superci-2cpu")["default"] = 1'
rm -rf "$T/r2"; cp -r "$R" "$T/r2"; rm -f "$T/r2/listener/bin/RELEASE.json"
out=$(env TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$D/release.sh" "$T/r2" "$here/testdata/ssh" 2>&1); rc=$?
[ $rc != 0 ] && [ -e "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json" ] && grep -qF "FAIL  launch templates (templates.sh)" <<< "$out" && ! grep -qF "refusing: a launch template" <<< "$out"
check $? "release.sh uploads past a dispatch template that is not on the pin yet, and verify-release.sh after the restart fails on it"
rm -rf "$T/r2"; W clean
# A release of a type change: the old type's template is still in EC2. TEMPLATES_SKIP deletes nothing (verify then fails on it, as before); a release deletes it after the
# restart and before verify, and verify passes.
W 'hibs()'; W "$OLDM"; W "$D8"
rm -rf "$T/r3"; cp -r "$R" "$T/r3"; rm -f "$T/r3/listener/bin/RELEASE.json"; : > "$FAKE_AWS/calls.log"
out=$(env TEMPLATES_SKIP="emergency: test" TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$D/release.sh" "$T/r3" "$here/testdata/ssh" 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "retire: skipped (TEMPLATES_SKIP)" <<< "$out" && [ "$(deletes)" = 0 ] && grep -qF "FAIL  launch templates (templates.sh)" <<< "$out" && grep -qF "$OLDN" <<< "$out" && inworld us-east-1 $OLDN
check $? "release.sh under TEMPLATES_SKIP deletes no template, and verify-release.sh fails on the retired one, with its line to run by hand"
rm -rf "$T/r3"; cp -r "$R" "$T/r3"; rm -f "$T/r3/listener/bin/RELEASE.json"; : > "$FAKE_AWS/calls.log"
out=$(env TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$D/release.sh" "$T/r3" "$here/testdata/ssh" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "deleted  us-east-1 $OLDN (lt-$OLDN)" <<< "$out" && grep -qF "deleted  us-east-2 $OLDN (lt-$OLDN)" <<< "$out" && [ "$(deletes)" = 2 ] && ! inworld us-east-1 $OLDN && ! inworld us-east-2 $OLDN &&
  inworld us-east-1 superci-pull-superci-8cpu-hib-m8a.2xlarge && inworld us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge && inworld us-east-1 superci-pull-superci-8cpu &&
  [ "$(grep -n 'deleted  us-east-1' <<< "$out" | head -1 | cut -d: -f1)" -lt "$(grep -n 'ok    launch templates' <<< "$out" | head -1 | cut -d: -f1)" ] && grep -qF "release verified: listener" <<< "$out"
check $? "release.sh deletes the retired template after the restart and before verify, in both regions, and verify-release.sh passes"; [ $rc = 0 ] || echo "$out" | tail -12 | sed 's/^/      /'
rm -rf "$T/r3"; W clean
# Docker off the critical path: a docker FAIL is printed and recorded and the release goes ahead (release.sh, no PARITY_DOCKER_REQUIRED).
rm -rf "$T/r4"; cp -r "$R" "$T/r4"; rm -f "$T/r4/listener/bin/RELEASE.json"; : > "$FAKE_AWS/calls.log"
dockerfail info "failed to connect to the docker API"
sed "s|^docker pull .*|docker pull FAIL toomanyrequests: You have reached your pull rate limit|" "$T/probe.txt" > "$T/probe2.txt"; mv "$T/probe2.txt" "$T/probe.txt"
out=$(env TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$D/release.sh" "$T/r4" "$here/testdata/ssh" 2>&1); rc=$?
RJ=$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json
rj() { python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$RJ" "$1"; }
[ $rc = 0 ] && grep -qE "^docker parity: FAIL \(.*info.*pull.*\)" <<< "$out" && grep -qF "docker info: FAILED: failed to connect to the docker API" <<< "$out" && grep -qF "parity: PASS: a job on" <<< "$out" &&
  grep -qF "reported, not refused" <<< "$out" && grep -qE "^release: docker parity: FAIL \(.*info.*pull.*\)" <<< "$out" && grep -qF "release verified: listener" <<< "$out"
check $? "release.sh reports a docker FAIL with its summary and goes ahead, to the end of the release"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
[ "$(rj parity)" = passed ] && rj docker_parity | grep -qE '^FAIL \(.*info.*pull.*\)$'; check $? "and its RELEASE.json records parity passed and docker_parity FAIL with the checks"
rm -rf "$T/r4"; cp "$here/testdata/parity-probe.txt" "$T/probe.txt"
ok "release.sh releases the listener" env SSH="$here/testdata/ssh" "$D/release.sh" "$R" "$here/testdata/ssh"
[ "$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["parity"])' "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json")" = passed ]
check $? "and its RELEASE.json records that the parity check passed"
[ "$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["docker_parity"])' "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json")" = PASS ]
check $? "and that docker parity passed (docker_parity PASS)"
cmp -s "$R/listener/bin/superci-pull" "$FAKE_HOST/usr/local/bin/superci-pull"; check $? "the listener runs the released binary"
# The canary: installed from the bucket by the release, its timers started and one observation run, and verify-release.sh checks it.
CH=$FAKE_HOST/opt/superci-canary
for f in tools/gate/canary.sh tools/gate/canaryd.py tools/gate/gate.py tools/gate/keymap.py tools/gate/readmodel.py tools/gate/keys.json tools/gate/coroute.json tools/gate/measure_only.json tools/gate/coroute.py tools/gate/ready.py tools/gate/stallrep.py tools/cost/costline.py tools/timeline/timeline.py tools/timeline/apptoken.py; do cmp -s "$W/pull/$f" "$CH/$f" || echo "differs: $f"; done | grep -q . ; check $((1 - $?)) "release.sh installs the canary's tools on the listener, as the commit has them"
units_ok() { for u in superci-canary.service superci-canary.timer superci-canary-observe.service superci-canary-observe.timer superci-canary-probe.service superci-canary-ready.service superci-canary-ready.timer; do cmp -s "$W/pull/deploy/$u" "$FAKE_HOST/etc/systemd/system/$u" || return 1; done; }
cmp -s "$W/pull/deploy/canary-aws-config" "$CH/aws-config" && [ "$(readlink "$CH/bin/python3")" = "$CANARY_PYTHON" ] && units_ok
check $? "and its units, its AWS profile and its python3"
grep -qxF "enable --now superci-canary-observe.timer superci-canary.timer" "$FAKE_HOST/systemctl.log" && grep -qxF "start superci-canary-observe.service" "$FAKE_HOST/systemctl.log" &&
  [ "$(grep -n 'daemon-reload' "$FAKE_HOST/systemctl.log" | tail -1 | cut -d: -f1)" -lt "$(grep -n 'enable --now superci-canary' "$FAKE_HOST/systemctl.log" | tail -1 | cut -d: -f1)" ]
check $? "and reloads systemd, then enables and starts both timers and runs one observation"
out=$(env SSH="$here/testdata/ssh" "$D/verify-release.sh" listener 2>&1); grep -qE "^ok    canary: timers active, SUPERCI_JOBS observed [0-9]+ s ago" <<< "$out"
check $? "verify-release.sh says the canary's timers are active and it ran within 180 s"; grep -q "^ok    canary" <<< "$out" || grep canary <<< "$out" | sed 's/^/      /'
CV() { env CANARY_TRIES=1 SSH="$here/testdata/ssh" "$D/verify-release.sh" listener; }
echo inactive > "$FAKE_HOST/systemd/superci-canary.timer"
refuses "verify-release.sh fails a canary whose tick timer is not active" "canary: superci-canary.timer is inactive" CV
echo active > "$FAKE_HOST/systemd/superci-canary.timer"
python3 -I -c 'import json,sys; p=sys.argv[1]; s=json.load(open(p)); s["jobs"]["at"] = s["ticked"]["at"] = "2026-11-28T00:00:00Z"; json.dump(s, open(p, "w"))' "$FAKE_HOST/var/lib/superci-canary/state.json"
refuses "verify-release.sh fails a canary that has not observed SUPERCI_JOBS or ticked for 3 minutes" "observe last read SUPERCI_JOBS" CV
out=$(CV 2>&1); grep -qF "the last tick began" <<< "$out"; check $? "and names the stale tick too"
"$here/testdata/ssh" "systemctl start superci-canary-observe.service"
out=$(CV 2>&1); grep -qE "^ok    canary: .*probe: account 243891825325, describe-alarms, gh version 2.62.0" <<< "$out"
check $? "verify-release.sh runs the canary's probe under its unit: the role is ci-runners, the alarms are read, gh runs"; grep -q "^ok    canary" <<< "$out" || grep canary <<< "$out" | sed 's/^/      /'
touch "$FAKE_HOST/no-gh"
refuses "verify-release.sh fails a canary whose probe cannot run gh, though its timers are active and fresh" "canary: the probe failed: gh --version: gh: command not found" CV
rm -f "$FAKE_HOST/no-gh"
# A release keeps the canary's state: the install writes nothing under /var/lib/superci-canary.
python3 -I -c 'import json,sys; p=sys.argv[1]; s=json.load(open(p)); s["keys"]["test-go"] = {"since": "2026-11-28T03:45:12Z"}; json.dump(s, open(p, "w"))' "$FAKE_HOST/var/lib/superci-canary/state.json"
rm -f "$R/listener/bin/RELEASE.json"
# The install script is fetched into a file mktemp makes: a fixed /tmp/canary-install.sh that another user made (here a link to a file of
# theirs) is neither written through nor run.
echo "theirs" > "$T/victim"; ln -sfn "$T/victim" "$FAKE_HOST/tmp/canary-install.sh"
ok "release.sh releases the listener again" env SSH="$here/testdata/ssh" "$D/release.sh" "$R" "$here/testdata/ssh"
[ "$(cat "$T/victim")" = theirs ] && [ -L "$FAKE_HOST/tmp/canary-install.sh" ] && ! ls "$FAKE_HOST"/tmp/canary-install.???????? > /dev/null 2>&1
check $? "and fetched canary-install.sh into a file of its own, not through a /tmp/canary-install.sh it did not make, and removed it"
rm -f "$FAKE_HOST/tmp/canary-install.sh"
[ "$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["keys"]["test-go"]["since"])' "$FAKE_HOST/var/lib/superci-canary/state.json")" = 2026-11-28T03:45:12Z ]
check $? "and the canary's state, a key's SINCE in it, is as it was"
# canary-install.sh takes no file whose sha256 is not RELEASE.json's.
L0=$FAKE_AWS/s3/superci-pull-243891825325; cp "$L0/tools/gate/canaryd.py" "$T/canaryd.py"; echo '# edit' >> "$L0/tools/gate/canaryd.py"; cp "$CH/tools/gate/canaryd.py" "$T/installed.py"
cp "$L0/deploy/canary-install.sh" "$FAKE_HOST/tmp/ci-install.sh"
refuses "canary-install.sh refuses a tool whose sha256 is not RELEASE.json's" "tools/gate/canaryd.py has sha256" "$here/testdata/ssh" "bash /tmp/ci-install.sh superci-pull-243891825325"
cmp -s "$T/installed.py" "$CH/tools/gate/canaryd.py"; check $? "and installs nothing"
refuses "verify-release.sh finds the edited tool in the bucket" "tools/gate/canaryd.py: sha256" CV
cp "$T/canaryd.py" "$L0/tools/gate/canaryd.py"
# The canary reads CloudWatch and Logs Insights and writes its state with the listener's role: a role without its statements is refused before any upload.
python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); d["Statement"]=[s for s in d["Statement"] if s["Sid"] != "CanaryReads"]; print(json.dumps(d))' "$here/listener-policy.json" > "$FAKE_AWS/role-policy.json"
cp "$L0/bin/RELEASE.json" "$T/released.canary"; : > "$FAKE_AWS/calls.log"; rm -f "$R/listener/bin/RELEASE.json"
refuses "release.sh refuses when the listener's role lacks a Canary statement" "the listener role lacks or differs in CanaryReads (listener-policy.json); run pull/deploy/canary-iam.sh --dry-run, then canary-iam.sh" "$D/release.sh" "$R" "$here/testdata/ssh"
cmp -s "$L0/bin/RELEASE.json" "$T/released.canary" && ! grep -q 's3 cp .*s3://superci-pull-243891825325' "$FAKE_AWS/calls.log"; check $? "and uploaded nothing"
rm "$FAKE_AWS/role-policy.json"
# A dispatch job a spot reclaim takes is kept on its machine's tags (rerun.go's TagLost), so a restart re-runs it: a role that may not
# write superci-pull-noticed-runner and superci-pull-noticed-job is refused before any upload, with the IAM step that grants them.
python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1]))
for s in d["Statement"]:
    if s["Sid"] == "TagAMachineIssuedOrNoticed":
        s["Condition"]["ForAllValues:StringEquals"]["aws:TagKeys"] = ["superci-pull-issued", "superci-pull-noticed"]
print(json.dumps(d))' "$here/listener-policy.json" > "$FAKE_AWS/role-policy.json"
cp "$L0/bin/RELEASE.json" "$T/released.tags"; : > "$FAKE_AWS/calls.log"; rm -f "$R/listener/bin/RELEASE.json"
refuses "release.sh refuses when the listener's role may not write a lost job's tags" "run pull/deploy/canary-iam.sh --dry-run --also TagAMachineIssuedOrNoticed" "$D/release.sh" "$R" "$here/testdata/ssh"
cmp -s "$L0/bin/RELEASE.json" "$T/released.tags" && ! grep -q 's3 cp .*s3://superci-pull-243891825325' "$FAKE_AWS/calls.log" &&
  grep -q 'iam simulate-principal-policy .*ec2:CreateTags' "$FAKE_AWS/calls.log"
check $? "and uploaded nothing, on the answer of IAM's simulator for ec2:CreateTags"
rm "$FAKE_AWS/role-policy.json"
ok "cache/deploy/release.sh releases the cache, through cache/deploy/up.sh" "$W/pull/cache/deploy/release.sh" "$R"
[ "$(cat "$FAKE_AWS/lambda/us-east-2/superci-pull-cache-mirror")" = "$(python3 -I -c 'import base64,hashlib,sys; print(base64.b64encode(hashlib.sha256(open(sys.argv[1],"rb").read()).digest()).decode())' "$R/cache/bin/pullcache-lambda-arm64.zip")" ]
check $? "the functions run the released zip"
cmp -s "$R/cache/bin/warm/superci-8cpu.list" "$FAKE_AWS/s3/superci-pull-cache-243891825325-us-east-2/bin/warm/superci-8cpu.list"
check $? "the cache buckets hold superci-8cpu's read set, as RELEASE.json names it"
ok "verify-release.sh passes on the release" env SSH="$here/testdata/ssh" "$D/verify-release.sh" all
# The listener check over the real ssh.sh and its key push (Nov 28: one ServiceException on the push failed a release that was
# fine). An ssh ahead on the PATH drops the options ssh.sh gives it and runs the command as testdata/ssh does.
mkdir -p "$T/eicbin"
cat > "$T/eicbin/ssh" << STUB
#!/bin/bash
while [ \$# -gt 0 ]; do case \$1 in *@*) shift; break ;; -i | -o) shift 2 ;; *) shift ;; esac; done
exec "$here/testdata/ssh" "\$@"
STUB
chmod +x "$T/eicbin/ssh"
VS() { env IC_BACKOFF=0 PATH="$T/eicbin:$PATH" SSH="$D/ssh.sh" "$D/verify-release.sh" listener; }
: > "$FAKE_AWS/calls.log"
ok "verify-release.sh passes the listener check over ssh.sh" VS
# Two ssh calls (#111): the listener's binary, then the canary's health (canaryd.py health), one key push each.
[ "$(grep -c send-ssh-public-key "$FAKE_AWS/calls.log")" = 2 ]; check $? "with one key push for each of its two ssh calls"
: > "$FAKE_AWS/calls.log"; printf 'ServiceException\n' > "$FAKE_AWS/eic-fail"
out=$(VS 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "ok    listener runs $C" <<< "$out" && grep -qF 'attempt 1 of 4 failed (ServiceException)' <<< "$out" && [ "$(grep -c send-ssh-public-key "$FAKE_AWS/calls.log")" = 3 ]
check $? "verify-release.sh passes it when the first key push fails with a ServiceException, the push made again"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
: > "$FAKE_AWS/calls.log"; printf 'AccessDeniedException\nServiceException\n' > "$FAKE_AWS/eic-fail"
out=$(VS 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "FAIL  listener runs sha256 , -version none" <<< "$out" && [ "$(grep -c send-ssh-public-key "$FAKE_AWS/calls.log")" = 3 ]
# The refused push is not tried again (1); the canary's health check then pushes its own key, which the fake fails once more with a ServiceException (2).
check $? "and still fails it when the push is refused, that push made once"
rm -f "$FAKE_AWS/eic-fail"
W 'hibs()'
ok "verify-release.sh passes the release with the hibernated pool's templates present" env SSH="$here/testdata/ssh" "$D/verify-release.sh" all
W clean
W 'T("us-east-1", "superci-pull-superci-2cpu")["default"] = 1; T("us-east-1", "superci-pull-superci-2cpu")["versions"]["1"] = "ami-0178d4ab7f659a2cc"'
out=$(env TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$D/verify-release.sh" all 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "us-east-1 superci-pull-superci-2cpu v1 (\$Default): names ami-0178d4ab7f659a2cc, not $P1" <<< "$out" && grep -qF "FAIL  launch templates (templates.sh)" <<< "$out" && grep -qF "release NOT verified: all" <<< "$out"
check $? "verify-release.sh fails a release whose dispatch template still has a default that is not the pin"
W clean
ok "deploy/up.sh moves the template once a release is in place" "$D/up.sh" 203.0.113.7/32
grep -q create-launch-template-version "$FAKE_AWS/calls.log"; check $? "and wrote a template version"

L=$FAKE_AWS/s3/superci-pull-243891825325; E=$FAKE_AWS/s3/superci-pull-cache-243891825325-us-east-1
V() { env SSH="$here/testdata/ssh" "$D/verify-release.sh" "$@"; }
cp "$L/deploy/sync.sh" "$T/sync.sh"; echo '# edit' >> "$L/deploy/sync.sh"
refuses "verify-release.sh finds an edited script" "deploy/sync.sh: sha256" V listener; cp "$T/sync.sh" "$L/deploy/sync.sh"
echo x > "$E/bin/stray"; refuses "verify-release.sh finds a file no release has" "bin/stray: not in RELEASE.json" V cache; rm "$E/bin/stray"
mkdir -p "$E/bin/hydrate"; echo '{}' > "$E/bin/hydrate/superci-4cpu.json"; ok "verify-release.sh lets an operator's hydration manifest be" V cache
touch "$FAKE_AWS/fail-list"; refuses "verify-release.sh fails a listing that fails" "could not be listed" V cache; rm "$FAKE_AWS/fail-list"
cp "$FAKE_HOST/usr/local/bin/superci-pull" "$T/running"; printf '#!/bin/sh\necho other\n' > "$FAKE_HOST/usr/local/bin/superci-pull"
refuses "verify-release.sh finds a listener running another binary" "listener runs sha256" V listener; cp "$T/running" "$FAKE_HOST/usr/local/bin/superci-pull"
echo junk >> "$E/bin/pullcache-lambda-arm64.zip"; : > "$FAKE_AWS/calls.log"
refuses "cache/deploy/up.sh refuses a zip that is not RELEASE.json's" "bin/pullcache-lambda-arm64.zip in superci-pull-cache-243891825325-us-east-1 has sha256" "$W/pull/cache/deploy/up.sh"
grep -q update-function-code "$FAKE_AWS/calls.log"; check $((1 - $?)) "and updated no function"
echo junk >> "$L/bin/superci-pull"
refuses "deploy/up.sh keeps the template when bin/superci-pull is not RELEASE.json's" "bin/superci-pull in superci-pull-243891825325 has sha256" "$D/up.sh" 203.0.113.7/32

cp -r "$R" "$T/bad"; rm "$T/bad/listener/bin/RELEASE.json"; printf '#!/bin/sh\necho a shim of no commit\n' > "$T/bad/listener/bin/superci-shim"
refuses "release.sh refuses a shim that does not carry the commit" "listener/bin/superci-shim does not carry $C" "$D/release.sh" "$T/bad" "$here/testdata/ssh"
rm -rf "$T/bad"; cp -r "$R" "$T/bad"; rm "$T/bad/listener/bin/RELEASE.json"; echo '# edit' >> "$T/bad/listener/deploy/health.sh"
refuses "release.sh refuses a script that is not the commit's" "listener/deploy/health.sh differs" "$D/release.sh" "$T/bad" "$here/testdata/ssh"
rm -rf "$T/bad"; cp -r "$R" "$T/bad"; rm "$T/bad/cache/bin/RELEASE.json"; echo /etc/ssh/ssh_host_ed25519_key >> "$T/bad/cache/bin/warm/superci-8cpu.list"
refuses "cache/deploy/release.sh refuses a read set that is not the commit's" "cache/bin/warm/superci-8cpu.list differs" "$W/pull/cache/deploy/release.sh" "$T/bad"
git -C "$W" config remote.origin.url https://github.com/someone/superci
refuses "release.sh refuses another origin" "not andrewcai8/superci" "$D/release.sh" "$R" "$here/testdata/ssh"
git -C "$W" config remote.origin.url https://github.com/andrewcai8/superci
git -C "$W" -c user.name=t -c user.email=t@t commit -q --allow-empty -m side; S=$(git -C "$W" rev-parse HEAD); git -C "$W" reset -q --hard "$C"
rm -rf "$T/bad"; cp -r "$R" "$T/bad"; rm "$T/bad/listener/bin/RELEASE.json"
printf '{"commit":"%s","built":"x"}\n' "$S" > "$T/bad/REVISION"
refuses "release.sh refuses a commit not on main" "is not on andrewcai8/superci main" "$D/release.sh" "$T/bad" "$here/testdata/ssh"

# A rollback to a commit from before the parity check and the pin, as main's 5d97ebc is: no pull/parity or
# deploy/parity.sh, no "image" in config.json, the image a literal ImageConfig of the NewFleet call (findImage's old rule:
# the pinned RunsOn build, or once RunsOn has deleted it the oldest newer one), an agent.py with no --probe. The check is
# this checkout's, the boot and image the commit's.
O=$T/old; mkdir -p "$O"; cp -r "$W/pull" "$O/pull"; rm -r "$O/pull/parity" "$O/pull/deploy/parity.sh"
python3 -I - "$O/pull" << 'PY2'
import re, sys
d = sys.argv[1]
m = open(f"{d}/main.go").read()
call = "NewFleet(ctx, cfg.Deployment, cfg.Account, cfg.Regions, cfg.Image)"
assert call in m, "main.go no longer calls " + call
m = m.replace(call, 'NewFleet(ctx, cfg.Deployment, cfg.Regions, ImageConfig{Owner: "135269210855", Name: "runs-on-v2.2-ubuntu24-full-x64-*", Pin: "20261102081424"})')
open(f"{d}/main.go", "w").write(m)
c = open(f"{d}/config.json").read()
c, n = re.subn(r'\n  "image": \{[^}]*\},', "", c)
assert n == 1, "config.json has no image map to take out"
open(f"{d}/config.json", "w").write(c)
a = open(f"{d}/agent.py").read()
a = re.sub(r'    if len\(argv\) == 3 and argv\[1\] == "--probe":\n.*\n', "", a)
open(f"{d}/agent.py", "w").write(a.replace("--probe", "-"))
PY2
G="git --git-dir=$W/.git --work-tree=$O"; GIT_INDEX_FILE=$T/old.index $G add -A pull
OLD=$(GIT_INDEX_FILE=$T/old.index $G write-tree | xargs $G -c user.name=t -c user.email=t@t commit-tree -p "$C" -m old)
$G push -q "$T/origin.git" "$OLD:refs/heads/main"
out=$("$D/parity.sh" "$OLD" 2>&1); grep -qF "from $OLD: boot.sh, hydrate-stop.sh, the regions (config.json), the image (main.go's ImageConfig, from before the pin)" <<< "$out" &&
  grep -qF ", agent.py (the commit's has no --probe)" <<< "$out" && grep -qF "parity: PASS" <<< "$out"
check $? "parity.sh checks a commit from before it and the pin: its boot and image, with this checkout's check and agent"
# Before the pin, the image is findImage's old rule over the builds EC2 lists by name: copies of two builds refuse.
printf 'runs-on-v2.2-ubuntu24-full-x64-20261120075252\tami-0east1\n' > "$FAKE_AWS/builds-us-east-1"
printf 'runs-on-v2.2-ubuntu24-full-x64-20261125104805\tami-0east2\n' > "$FAKE_AWS/builds-us-east-2"
refuses "parity.sh refuses a commit from before the pin whose regions would boot two builds" "jobs would run on two images" "$D/parity.sh" "$OLD"
rm "$FAKE_AWS/builds-us-east-1" "$FAKE_AWS/builds-us-east-2"
# and the pinned build is gone, so the oldest newer one.
printf '%s\n' 'runs-on-v2.2-ubuntu24-full-x64-20261020000000	ami-0older' 'runs-on-v2.2-ubuntu24-full-x64-20261125104805	ami-0newest' \
  'runs-on-v2.2-ubuntu24-full-x64-20261120075252	ami-0oldestnewer' > "$FAKE_AWS/builds"
: > "$FAKE_AWS/calls.log"
out=$("$D/parity.sh" "$OLD" 2>&1); grep -qF "parity: booting ami-0oldestnewer (build 20261120075252 of 135269210855/runs-on-v2.2-ubuntu24-full-x64-*, pin 20261102081424" <<< "$out" && grep -qF "parity: PASS: a job on ami-0oldestnewer" <<< "$out"
check $? "parity.sh boots the image a commit from before the pin would (findImage's old rule) and passes"; rm "$FAKE_AWS/builds"
grep -qE -- "run-instances .*--image-id ami-0oldestnewer( |$)" "$FAKE_AWS/calls.log"; check $? "and the machine it boots is that build"
# A commit that names neither a pin nor an ImageConfig boots this checkout's pin.
N=$T/neither; rm -rf "$N"; cp -r "$O" "$N"; sed -i 's/ImageConfig{[^}]*}/img/' "$N/pull/main.go"
GN="git --git-dir=$W/.git --work-tree=$N"; GIT_INDEX_FILE=$T/neither.index $GN add -A pull
NEITHER=$(GIT_INDEX_FILE=$T/neither.index $GN write-tree | xargs $GN -c user.name=t -c user.email=t@t commit-tree -p "$C" -m neither)
out=$("$D/parity.sh" "$NEITHER" 2>&1); grep -qF "the image (config.json's pin; the commit names none)" <<< "$out" && grep -qF "parity: booting $P1 " <<< "$out" && grep -qF "parity: PASS" <<< "$out"
check $? "parity.sh boots this checkout's pin for a commit that names no image"
rm -rf "$T/oldrel"; cp -r "$R" "$T/oldrel"; rm -f "$T/oldrel/listener/bin/RELEASE.json"
printf '{"commit":"%s","built":"2026-11-25T00:00:00Z"}\n' "$OLD" > "$T/oldrel/REVISION"
printf '#!/bin/sh\n# %s\ncase "$1" in -version) echo %s ;; -validate) cat > /dev/null; echo valid ;; esac\n' "$OLD" "$OLD" > "$T/oldrel/listener/bin/superci-pull"
(cd "$here/.." && CGO_ENABLED=0 GOFLAGS=-buildvcs=false go build -trimpath -ldflags="-s -w -X main.revision=$OLD" -o "$T/oldrel/listener/bin/superci-shim" ./shim)
ok "release.sh releases a rollback to a commit from before the parity check" env SSH="$here/testdata/ssh" "$D/release.sh" "$T/oldrel" "$here/testdata/ssh"
# An emergency release past the check: PARITY_SKIP's reason is printed and recorded, and no machine is booted.
sed 's/^umask .*/umask 0077/' "$here/testdata/parity-probe.txt" > "$T/probe.txt"; : > "$FAKE_AWS/calls.log"
rm -f "$T/oldrel/listener/bin/RELEASE.json"
out=$(PARITY_SKIP="incident 12: roll back now" SSH="$here/testdata/ssh" "$D/release.sh" "$T/oldrel" "$here/testdata/ssh" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "parity: SKIPPED for $OLD by PARITY_SKIP: incident 12: roll back now" <<< "$out" && ! grep -q run-instances "$FAKE_AWS/calls.log" &&
  [ "$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["parity"])' "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json")" = "skipped: incident 12: roll back now" ] &&
    [ "$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["docker_parity"])' "$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json")" = "skipped: incident 12: roll back now" ]
check $? "release.sh with PARITY_SKIP releases without the check, prints the reason and records it in RELEASE.json"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
# A commit from before the pin has none: its pin is not checked, and its dispatch templates need only an image that is available.
out=$(TC --commit "$OLD" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "note  us-east-1: the commit names no image pin (it is from before the pin): its pin is not checked" <<< "$out"
check $? "templates.sh --commit of a commit from before the pin notes that it has none, and passes"

# A rollback releases a commit whose pin is not the one the templates name (Nov 28: a release of an older commit, whose
# "image" is our other copy of the machine image, was refused before any upload because the identity templates name
# today's pin). The released commit's own pin must be usable; the identity and listener templates need only an image
# that exists (and is ours, for an identity host); the dispatch templates are the commit's pin once its listener runs.
# A commit that pins PB for us-east-1, our other available copy, on main beside the commits above.
PB=ami-0eeee5555ffff6666
cp "$here/testdata/parity-probe.txt" "$T/probe.txt"
sed -i "s/$P1/$PB/" "$W/pull/config.json"; git -C "$W" -c user.name=t -c user.email=t@t commit -q -am "pin B"; CB=$(git -C "$W" rev-parse HEAD); git -C "$W" reset -q --hard "$C"
git -C "$W" push -q -f "$T/origin.git" "$CB:refs/heads/main"
rm -rf "$T/rb"; cp -r "$R" "$T/rb"; rm -f "$T/rb/listener/bin/RELEASE.json"
printf '{"commit":"%s","built":"2026-11-25T00:00:00Z"}\n' "$CB" > "$T/rb/REVISION"
printf '#!/bin/sh\n# %s\ncase "$1" in -version) echo %s ;; -validate) cat > /dev/null; echo valid ;; esac\n' "$CB" "$CB" > "$T/rb/listener/bin/superci-pull"
(cd "$here/.." && CGO_ENABLED=0 GOFLAGS=-buildvcs=false go build -trimpath -ldflags="-s -w -X main.revision=$CB" -o "$T/rb/listener/bin/superci-shim" ./shim)
RB() { rm -f "$T/rb/listener/bin/RELEASE.json" "$T/rb/listener.RELEASE.json"; env TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$@" "$D/release.sh" "$T/rb" "$here/testdata/ssh"; }
RELEASED=$FAKE_AWS/s3/superci-pull-243891825325/bin/RELEASE.json
json() { python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], "none"))' "$@"; }
# The identity templates name pin A (P1); the dispatch templates are on B, as the listener of the rolled-back release makes them.
W clean; W 'T("us-east-1", "superci-pull-superci-2cpu")["versions"] = {"1": "'$P1'", "2": "'$PB'"}'
out=$(TC --pre-upload --commit "$CB" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "ok    us-east-1: the commit's pin $PB" <<< "$out" && grep -qF "note  us-east-1 superci-pull-identity-us-east-1a v1 (\$Default): image $P1 is not the commit's pin $PB" <<< "$out" &&
  grep -qF "launch templates ok: pre" <<< "$out"
check $? "templates.sh --pre-upload --commit passes identity templates on our other copy of the image, with a note"; [ $rc = 0 ] || echo "$out" | tail -5 | sed 's/^/      /'
out=$(RB 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "image $P1 is not the commit's pin $PB" <<< "$out" && ! grep -qF "refusing: the commit's pin" <<< "$out" && [ "$(json "$RELEASED" commit)" = "$CB" ] && [ "$(json "$RELEASED" templates)" = passed ]
check $? "release.sh of that commit goes past the template check, uploads, and its RELEASE.json records templates: passed"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
# The full check after the restart reads the commit the release is, not this checkout's config.json.
ok "verify-release.sh passes the release: dispatch templates on the released commit's pin, identity templates on our other copy" V listener
out=$(V listener 2>&1); grep -qF "note  us-east-1 superci-pull-identity-us-east-1a v1 (\$Default): image $P1 is not the commit's pin $PB" <<< "$out"
check $? "and notes the identity templates that are not the commit's pin"
ok "templates.sh --commit passes dispatch templates on the commit's pin, identity templates on our other copy" TC --commit "$CB"
W 'T("us-east-1", "superci-pull-superci-2cpu")["versions"]["2"] = "'$P1'"'
out=$(TC --commit "$CB" 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "us-east-1 superci-pull-superci-2cpu v2 (\$Latest): names $P1, not $PB, config.json's pin for us-east-1" <<< "$out"
check $? "templates.sh --commit fails a dispatch template on another image than the commit's pin, though ours and available"
refuses "verify-release.sh fails it too" "us-east-1 superci-pull-superci-2cpu v2 (\$Latest): names $P1, not $PB" V listener
W 'T("us-east-1", "superci-pull-superci-2cpu")["versions"]["2"] = "'$PB'"'

# The released commit's own pin must be usable: refused, naming the region, the AMI and why, and nothing uploaded. (The
# parity check boots the pin too and refuses first, in its own words, so these releases skip it to reach the template check.)
cp "$RELEASED" "$T/released.before"
pin_refused() { # name, the change to the world, what is said
  local name=$1 change=$2 want=$3
  W clean; W "$change"; : > "$FAKE_AWS/calls.log"
  refuses "templates.sh --pre-upload --commit refuses $name" "$want" TC --pre-upload --commit "$CB"
  refuses "release.sh refuses $name" "$want" RB env PARITY_SKIP="parity is not under test"
  cmp -s "$RELEASED" "$T/released.before" && ! grep -q 's3 cp .*s3://superci-pull-243891825325' "$FAKE_AWS/calls.log"; check $? "and uploaded nothing"
}
pin_refused "a commit whose pin EC2 does not list" 'w["us-east-1"]["images"]["'$PB'"] = None' \
  "us-east-1: the commit's pin $PB does not exist (EC2 does not list it)"
pin_refused "a commit whose pin is another account's" 'w["us-east-1"]["images"]["'$PB'"] = {"OwnerId": "135269210855", "State": "available"}' \
  "us-east-1: the commit's pin $PB is owned by 135269210855, not 243891825325"
pin_refused "a commit whose pin is not available" 'w["us-east-1"]["images"]["'$PB'"] = {"OwnerId": "243891825325", "State": "pending"}' \
  "us-east-1: the commit's pin $PB is pending, not available"
# An identity template on an image EC2 does not list is still refused: the rollback relaxes the pin, not the image.
pin_refused "an identity template on an image EC2 does not list, though the commit's pin is fine" 'w["us-east-1"]["images"]["'$P1'"] = None' \
  "us-east-1 superci-pull-identity-us-east-1a v1 (\$Default): image $P1 does not exist (EC2 does not list it)"

# TEMPLATES_SKIP=<reason>: an emergency release past the template check, printed and recorded as PARITY_SKIP is; an empty one is refused.
W clean; W 'w["us-east-1"]["images"]["'$PB'"] = None'; : > "$FAKE_AWS/calls.log"
out=$(RB env PARITY_SKIP="parity is not under test" TEMPLATES_SKIP="incident 13: roll back now" 2>&1)
grep -qF "templates: SKIPPED for $CB by TEMPLATES_SKIP: incident 13: roll back now" <<< "$out" && ! grep -qF "refusing: the commit's pin" <<< "$out" &&
  [ "$(json "$RELEASED" templates)" = "skipped: incident 13: roll back now" ] && [ "$(json "$RELEASED" commit)" = "$CB" ] && [ "$(json "$RELEASED" parity)" = "skipped: parity is not under test" ]
check $? "release.sh with TEMPLATES_SKIP releases past the template check, prints the reason and records it in RELEASE.json"
grep -qF "release NOT verified: listener" <<< "$out"; check $? "and the verification after the restart still reports the pin EC2 does not list"
cp "$RELEASED" "$T/released.before"; : > "$FAKE_AWS/calls.log"
refuses "release.sh refuses an empty TEMPLATES_SKIP" "TEMPLATES_SKIP needs a reason" RB env PARITY_SKIP="parity is not under test" TEMPLATES_SKIP=
refuses "and a TEMPLATES_SKIP of spaces" "TEMPLATES_SKIP needs a reason" RB env PARITY_SKIP="parity is not under test" TEMPLATES_SKIP="  "
cmp -s "$RELEASED" "$T/released.before" && ! grep -q 's3 cp .*s3://superci-pull-243891825325\|run-instances' "$FAKE_AWS/calls.log"; check $? "and uploaded nothing"

# The config that ships. This suite's main carries the routed override (deploy/override.routed.json) for its hibernated-pool legs, so none of
# them ran deploy/override.json as it is checked in: no hibernated reserve while nothing routes to superci. A release of a commit that holds
# the checked-in override, with the hibernated pool's templates the old release made still in EC2 (the listener makes templates and never
# deletes one): templates.sh retire keeps each, as their types are still launched, so verify-release.sh must pass, noting each.
W clean; W 'hibs()'
[ "$(python3 -I -c 'import json,sys; o=json.load(open(sys.argv[1]))["sizes"]; print(o["superci-4cpu"]["hibernated"], o["superci-8cpu"]["hibernated"])' "$here/override.json")" = "0 0" ]
check $? "(the checked-in deploy/override.json keeps no hibernated reserve, for superci-4cpu or superci-8cpu)"
cp "$here/override.json" "$HOV"; git -C "$W" -c user.name=t -c user.email=t@t commit -q -am "the shipped override"; SHIP=$(git -C "$W" rev-parse HEAD); git -C "$W" reset -q --hard "$C"
git -C "$W" push -q -f "$T/origin.git" "$SHIP:refs/heads/main"
cp "$here/testdata/parity-probe.txt" "$T/probe.txt"
out=$(TC --commit "$SHIP" 2>&1); rc=$?
[ $rc = 0 ] && ! grep -q '^FAIL' <<< "$out" && [ "$(grep -c 'kept for the next turn-on of the pool' <<< "$out")" = 22 ] && grep -qF "launch templates ok: all" <<< "$out"
check $? "templates.sh --commit of the shipped override passes the pool's 22 templates as notes (5 types of superci-4cpu and 6 of superci-8cpu, in 2 regions)"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
rm -rf "$T/ship"; cp -r "$R" "$T/ship"; rm -f "$T/ship/listener/bin/RELEASE.json"
printf '{"commit":"%s","built":"2026-11-25T00:00:00Z"}\n' "$SHIP" > "$T/ship/REVISION"
printf '#!/bin/sh\n# %s\ncase "$1" in -version) echo %s ;; -validate) cat > /dev/null; echo valid ;; esac\n' "$SHIP" "$SHIP" > "$T/ship/listener/bin/superci-pull"
(cd "$here/.." && CGO_ENABLED=0 GOFLAGS=-buildvcs=false go build -trimpath -ldflags="-s -w -X main.revision=$SHIP" -o "$T/ship/listener/bin/superci-shim" ./shim)
cp "$here/override.json" "$T/ship/listener/config/config.json"
: > "$FAKE_AWS/calls.log"
out=$(env TEMPLATES_TRIES=1 SSH="$here/testdata/ssh" "$D/release.sh" "$T/ship" "$here/testdata/ssh" 2>&1); rc=$?
[ $rc = 0 ] && grep -qF "release verified: listener" <<< "$out" && ! grep -q 'FAIL' <<< "$out" && [ "$(json "$RELEASED" commit)" = "$SHIP" ] && [ "$(deletes)" = 0 ] &&
  grep -qF "retire: 0 deleted, 22 refused" <<< "$out" && [ "$(grep -c 'kept for the next turn-on of the pool' <<< "$out")" = 22 ] &&
  grep -qF "note  us-east-2 superci-pull-superci-8cpu-hib-m8a.2xlarge (lt-superci-pull-superci-8cpu-hib-m8a.2xlarge): kept for the next turn-on of the pool" <<< "$out"
check $? "release.sh of the shipped override, with the pool's templates in EC2, retires none, passes verify-release.sh, and notes the 22 it kept"; [ $rc = 0 ] || echo "$out" | tail -14 | sed 's/^/      /'
kept=0
for r in us-east-1 us-east-2; do
  for n in superci-pull-superci-4cpu-hib-m8azn.xlarge superci-pull-superci-4cpu-hib-m8a.xlarge superci-pull-superci-4cpu-hib-r8a.xlarge superci-pull-superci-8cpu-hib-m8a.2xlarge; do
    inworld $r $n || { kept=1; echo "      $r $n is gone"; }
  done
done
check $kept "and every one of them is still in EC2, for the turn-on that reuses them"
ok "and verify-release.sh listener passes it once more" V listener
W clean
exit $failed
