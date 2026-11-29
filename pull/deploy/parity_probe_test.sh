#!/bin/bash
# parity/probe.sh's docker checks against a fake docker (testdata/parity-fakebin), and what parity/compare.py makes of what
# they print: docker working passes; each way it can fail (no server, only sudo can reach it, buildx missing, a build, a pull,
# a network, a service that never starts or never becomes healthy, a round trip from a second container or from the host, a
# cleanup that leaves something) prints its check's FAIL line and fails the comparison with that check's name; the checks use
# no sudo and no --privileged, are bounded, and leave nothing running. Run by parity_probe_script_test.go; needs bash and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d)
cleanup() { for p in "$T"/*/pid; do [ -e "$p" ] && kill "$(cat "$p")" 2> /dev/null; done; rm -rf "$T"; }
trap cleanup EXIT
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
FAKE=$here/deploy/testdata/parity-fakebin
# The manifest the docker checks are held against: the real manifest's docker lines, with the umask and cmd compare.py wants to see in a probe.
grep -E '^docker ' "$here/parity/blacksmith-ubuntu-2404.txt" > "$T/manifest.txt"
{ echo 'umask 0022'; cat "$T/manifest.txt"; } > "$T/manifest-all.txt"
[ "$(wc -l < "$T/manifest.txt")" = 11 ]; check $? "the manifest holds the eleven docker checks"
# A port the service can be published on here: megpt's jobs use 6379, which a host may hold (a redis), so the test moves it.
PORT=$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')

# left <case>: what of the fake docker's state the case left, one name a line.
left() { find "$T/$1/containers" "$T/$1/networks" "$T/$1/images" -type f -printf '%f\n' 2> /dev/null; }
# probe <case> <mode> [env...]: runs probe.sh as a job would (its own PATH ahead of the fake docker) and leaves its output in $T/<case>/probe.txt.
probe() {
  local c=$1 mode=$2
  shift 2
  mkdir -p "$T/$c"
  env FAKE_DOCKER="$T/$c" FAKE_MODE="$mode" PATH="$FAKE:$PATH" PARITY_DOCKER_BUDGET=60 PARITY_DOCKER_CLEAN_CAP=10 PARITY_DOCKER_HEALTH_WAIT=3 PARITY_DOCKER_PORT=$PORT "$@" \
    bash "$here/parity/probe.sh" > "$T/$c/probe.txt" 2> "$T/$c/err.txt"
  echo $? > "$T/$c/rc"
}
# held <case> [--docker-required]: compare.py's differences for the case's output, against the manifest alone.
held() { local c=$1; shift; python3 -I "$here/parity/compare.py" "$@" "$T/manifest.txt" "$T/$c/probe.txt"; }
# fails <name> <mode> <check> <text that the probe line holds> [env...]: the check's FAIL line, compare's difference that names it, and nothing left.
fails() {
  local name=$1 mode=$2 chk=$3 want=$4 c out
  shift 4
  c=$(echo "$name" | tr -c 'a-z0-9\n' '-')
  probe "$c" "$mode" "$@"
  out=$(held "$c" --docker-required 2>&1); local rc=$?
  grep -q "^docker $chk FAIL .*$want" "$T/$c/probe.txt" && [ $rc = 1 ] && grep -q "^docker $chk: FAILED: .*$want" <<< "$out"
  check $? "$name: the probe prints docker $chk FAIL and parity names it, with --docker-required"
  grep -q "^docker $chk FAIL" "$T/$c/probe.txt" || { grep '^docker' "$T/$c/probe.txt" | sed 's/^/      /'; }
  out=$(held "$c" 2>&1); rc=$?
  [ $rc = 0 ] && grep -q "^docker $chk: FAILED: .*$want" <<< "$out" && grep -qE "^docker parity: FAIL \\(.*\\b$chk\\b.*\\)$" <<< "$out" && grep -q '^parity: the job environment matches' <<< "$out"
  check $? "$name: and by default reports it with docker parity: FAIL ($chk) and does not fail parity"
  [ "$(cat "$T/$c/rc")" = 0 ]; check $? "$name: the probe itself exits 0 (the comparison decides)"
}

# Docker works: every check ok, parity holds, the recorded values are there, and what the jobs do is what ran.
probe ok ""
out=$(held ok --docker-required 2>&1); rc=$?
[ $rc = 0 ] && grep -q "parity: the job environment matches" <<< "$out" && grep -qx "docker parity: PASS" <<< "$out"; check $? "docker working passes parity, even with --docker-required, and prints docker parity: PASS"; [ $rc = 0 ] || echo "$out" | sed 's/^/      /'
[ "$(grep -c '^docker .* ok' "$T/ok/probe.txt")" = 11 ] && ! grep -q '^docker .* FAIL' "$T/ok/probe.txt"; check $? "and prints its eleven docker lines, all ok"
grep -qx 'dockerinfo storage-driver overlayfs' "$T/ok/probe.txt" && grep -qx 'dockerinfo cgroup-driver systemd' "$T/ok/probe.txt" && grep -qx 'dockerinfo version 28.0.4' "$T/ok/probe.txt" &&
  grep -qx 'dockerinfo cgroup-version 2' "$T/ok/probe.txt" && grep -qx 'dockerinfo buildx 0.20.1' "$T/ok/probe.txt" && grep -qE '^dockerinfo seconds [0-9]+$' "$T/ok/probe.txt"
check $? "and records the docker version, storage driver, cgroup driver and version, buildx version and the seconds it took"
! grep -q 'sudo\|--privileged' "$T/ok/calls.log"; check $? "and ran docker with no sudo and no --privileged"
grep -q '^docker info --format' "$T/ok/calls.log" && grep -q '^docker buildx version' "$T/ok/calls.log" && grep -q '^docker buildx build .*--load .*-t superci-parity-' "$T/ok/calls.log" && ! grep -q -- '--push' "$T/ok/calls.log" &&
  grep -q '^docker network create ' "$T/ok/calls.log" && grep -q "^docker run -d --name superci-parity-[0-9]*-redis .*--network superci-parity-[0-9]*-net .*--health-cmd redis-cli ping --health-interval 2s .*-p $PORT:6379 redis:7-alpine\$" "$T/ok/calls.log" &&
  grep -q '^docker run --rm .*--network superci-parity-[0-9]*-net redis:7-alpine redis-cli -h redis ping' "$T/ok/calls.log" && grep -q '^docker pull -q redis:7-alpine$' "$T/ok/calls.log"
check $? "and ran what a service container job runs: info, buildx, a build with no push, a network, redis:7-alpine with a health command on every address at the job's port, a ping from a second container"
grep -qx "docker service-published ok localhost:$PORT" "$T/ok/probe.txt" && ! grep -q -- '-p 127.0.0.1' "$T/ok/calls.log"; check $? "and reached the service from the host at localhost, not on a loopback-only publish"
[ "$(cat "$T/ok/Dockerfile.seen")" = "$(printf 'FROM scratch\nCOPY probe.txt /probe.txt')" ]; check $? "and built a two-line Dockerfile"
[ -z "$(left ok)" ] && ! kill -0 "$(cat "$T/ok/pid")" 2> /dev/null; check $? "and left no container, network, image or service running"

fails "no docker server" noserver info "failed to connect"
grep -q '^docker buildx FAIL not run: docker info failed' "$T/no-docker-server/probe.txt" && grep -q '^docker service-published FAIL not run' "$T/no-docker-server/probe.txt" && grep -q '^docker cleanup ok nothing was started' "$T/no-docker-server/probe.txt"
check $? "a missing server also fails every check after it, as not run, and cleanup has nothing to do"
fails "docker needs sudo" denied no-sudo "only sudo can" FAKE_X=1
grep -q '^docker info FAIL permission denied' "$T/docker-needs-sudo/probe.txt"; check $? "a socket the runner cannot use fails docker info too, with docker's own words"
fails "docker beyond even sudo" denied no-sudo "sudo does not help" FAKE_NO_SUDO=1
fails "the probe runs as root" "" no-sudo "runs as root" FAKE_ROOT=1
fails "buildx missing" nobuildx buildx "not a docker command"
grep -q '^docker build FAIL not run' "$T/buildx-missing/probe.txt"; check $? "a missing buildx fails the build as not run"
fails "the build fails" buildfail build "failed to solve"
fails "the pull is refused" pullfail pull "rate limit"
fails "the network is not made" netfail network "non-overlapping"
fails "the service does not start" runfail service-healthy "driver failed"
grep -q '^docker port FAIL not run: the service did not start' "$T/the-service-does-not-start/probe.txt"; check $? "a service that does not start fails the port check as not run"
fails "the port is in use" portinuse port "$PORT is in use.*address already in use" FAKE_X=1
grep -q '^docker service-healthy FAIL not run: the port' "$T/the-port-is-in-use/probe.txt" && grep -q '^docker service-published FAIL not run' "$T/the-port-is-in-use/probe.txt"
check $? "a port in use is its own check (port), and fails the service checks after it as not run"
fails "the service is never healthy" neverhealthy service-healthy "not healthy after [0-9]* s (it waits 3): starting"
fails "the service turns unhealthy" unhealthy service-healthy "unhealthy"
grep -q '^docker service-network FAIL not run: the service never became healthy' "$T/the-service-is-never-healthy/probe.txt" && grep -q '^docker cleanup ok$' "$T/the-service-is-never-healthy/probe.txt"
check $? "a service that is not healthy fails both round trips as not run, and is still cleaned up"
fails "the round trip from a second container fails" rtfail service-network "Name or service not known"
fails "nothing answers on the published port" nopublished service-published "PING to localhost:$PORT: no answer"
fails "cleanup leaves a container" leak cleanup "left behind: container superci-parity-"
fails "cleanup cannot list what is left" listfail cleanup "could not list the containers left"
# The bounds: a docker that stops answering ends the docker section within its budget and its cleanup cap, never longer.
# timed <name> <mode> <most seconds> [env...]: the probe's seconds for the case, and that the comparison still lets a release go ahead by default.
timed() {
  local name=$1 mode=$2 most=$3 c t0 took out rc
  shift 3
  c=$(echo "$name" | tr -c 'a-z0-9\n' '-')
  t0=$SECONDS; probe "$c" "$mode" "$@"; took=$((SECONDS - t0))
  [ "$took" -le "$most" ] && [ "$(cat "$T/$c/rc")" = 0 ]; check $? "$name: the probe ends within $most s (took $took s) and exits 0"
  out=$(held "$c" 2>&1); rc=$?
  [ $rc = 0 ] && grep -qE '^docker parity: FAIL \(' <<< "$out"; check $? "$name: and parity by default reports docker's FAIL and goes ahead"
}
# The daemon answers docker info and then every call hangs: buildx and the pull are cut at the budget (4 s), nothing is started.
timed "a daemon that hangs after docker info" hang 14 PARITY_DOCKER_BUDGET=4 PARITY_DOCKER_CLEAN_CAP=4
grep -q '^docker info ok' "$T/a-daemon-that-hangs-after-docker-info/probe.txt" && grep -q '^docker pull FAIL' "$T/a-daemon-that-hangs-after-docker-info/probe.txt"; check $? "and says which step it hung at"
# The service runs and then the daemon hangs: the health wait stops at the spent budget (it has 100 s of its own), and the cleanup, which
# cannot list anything, is cut at its cap and fails rather than reporting nothing left.
timed "a daemon that hangs once the service runs" hangafterrun 16 PARITY_DOCKER_BUDGET=5 PARITY_DOCKER_CLEAN_CAP=4 PARITY_DOCKER_HEALTH_WAIT=100
c=a-daemon-that-hangs-once-the-service-runs
grep -q '^docker service-healthy FAIL .*budget' "$T/$c/probe.txt"; check $? "the health wait names the spent budget"
grep -q '^docker cleanup FAIL could not list' "$T/$c/probe.txt"; check $? "and the cleanup that could list nothing fails (it does not say ok)"
# A service that never gets healthy keeps polling inside its own wait (100 s here), but not past the budget.
timed "a service that polls past the budget" neverhealthy 14 PARITY_DOCKER_BUDGET=6 PARITY_DOCKER_HEALTH_WAIT=100
grep -q '^docker service-healthy FAIL .*budget' "$T/a-service-that-polls-past-the-budget/probe.txt"; check $? "and its health wait stops at the budget, not at its own wait"
# The bound: with docker slow, the section stops at its budget (3 s here) and reports it, and the whole probe is far under what the steps would take.
t0=$SECONDS
probe slow slow PARITY_DOCKER_BUDGET=3
took=$((SECONDS - t0))
out=$(held slow --docker-required 2>&1); rc=$?
[ $rc = 1 ] && grep -q "s budget" "$T/slow/probe.txt" && grep -q '^docker cleanup ok' "$T/slow/probe.txt"; check $? "a slow docker stops at the docker checks' budget, names it, and still cleans up"
[ "$took" -lt 25 ]; check $? "and the whole probe took ${took} s, not the sum of every step's bound"
# A probe from before the docker checks (no docker line) fails each one by name rather than passing.
grep -v '^docker' "$T/ok/probe.txt" > "$T/old-probe.txt"
out=$(python3 -I "$here/parity/compare.py" --docker-required "$T/manifest.txt" "$T/old-probe.txt" 2>&1); rc=$?
[ $rc = 1 ] && [ "$(grep -c '^docker .*: the probe printed no such check' <<< "$out")" = 11 ]; check $? "a probe with no docker lines fails all eleven checks by name, with --docker-required"
out=$(python3 -I "$here/parity/compare.py" "$T/manifest.txt" "$T/old-probe.txt" 2>&1); rc=$?
[ $rc = 0 ] && grep -qE '^docker parity: FAIL \(build, buildx, cleanup, info, network, no-sudo, port, pull, service-healthy, service-network, service-published\)$' <<< "$out"; check $? "and by default summarises all eleven and passes"
# A difference that is not docker's stays fatal by default, whatever docker did.
sed 's/^umask .*/umask 0077/' "$T/ok/probe.txt" > "$T/umask-probe.txt"
out=$(python3 -I "$here/parity/compare.py" "$T/manifest-all.txt" "$T/umask-probe.txt" 2>&1); rc=$?
[ $rc = 1 ] && grep -q "umask: 0077, Blacksmith's job has 0022" <<< "$out" && grep -qx 'docker parity: PASS' <<< "$out"; check $? "a difference that is not docker's fails parity by default, beside docker parity: PASS"
exit $failed
