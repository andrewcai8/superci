#!/bin/bash
# The job environment as a job sees it, one fact a line, for pull/parity/compare.py to hold against a runner's manifest
# (pull/parity/blacksmith-ubuntu-2404.txt). Run it as a job step, or as the job's own process would run (agent.py --probe):
#
#   umask 0022                       the file mode mask
#   user runner                      the user, its uid and gid, its groups and HOME
#   sudo <rule>                      each of `sudo -n -l`'s rules
#   ulimit <flag> <value>            ulimit -a, by its flag
#   env <NAME>                       the name of each environment variable (never its value)
#   cmd <name>                       each command on PATH (compgen -c)
#   pkg <package> <version>          each installed Debian package
#   tool <name> <version> <path>     the key tools, `-` where one is missing
#   docker <check> ok [detail]       a check of docker as megpt's jobs use it, run as this user with no sudo (below):
#   docker <check> FAIL <why>        info, no-sudo, buildx, build, pull, network, port, service-healthy, service-network,
#                                    service-published, cleanup; compare.py fails a check the manifest holds that is not ok
#   dockerinfo <key> <value>         what the docker checks recorded (version, storage-driver, cgroup-driver, cgroup-version,
#                                    buildx, seconds), evidence for a later comparison: compare.py does not hold them
#
# It prints no value of any variable and reads nothing a job could not. The docker checks pull one small image (REDIS_IMAGE),
# start a container and a network and remove them: they are bounded as a whole (DOCKER_BUDGET, and the cleanup's own cap after
# it) and leave nothing behind.
set -u
LC_ALL=C
export LC_ALL
echo "umask $(umask)"
echo "user $(id -un)"
echo "uid $(id -u)"
echo "gid $(id -g) $(id -gn)"
echo "groups $(id -Gn | tr ' ' '\n' | sort | paste -sd, -)"
echo "home ${HOME:-}"
sudo -n -l 2> /dev/null | sed -n 's/^    //p' | sed 's/^/sudo /' | sort -u
ulimit -a | sed -n 's/.*(\(-[a-zA-Z]\)) *\(.*\)$/ulimit \1 \2/p; s/.*(\([a-z]*\), *\(-[a-zA-Z]\)) *\(.*\)$/ulimit \2 \3/p' | sort -u
compgen -e | sort -u | sed 's/^/env /'
compgen -c | grep -v '[[:space:]]' | sort -u | sed 's/^/cmd /'
dpkg-query -W -f '${Package} ${Version}\n' 2> /dev/null | sort -u | sed 's/^/pkg /'
# version <command> <args>: the first version-looking word the command prints.
version() {
  local out
  out=$(timeout 10 "$@" 2>&1 < /dev/null | head -5) || :
  printf '%s\n' "$out" | grep -o '[0-9][0-9]*\.[0-9][0-9]*\(\.[0-9][0-9]*\)\?' | head -1
}
tool() {
  local name=$1 path v
  shift
  path=$(command -v "$name" 2> /dev/null) || { echo "tool $name - -"; return; }
  v=$(version "$path" "$@")
  echo "tool $name ${v:--} $path"
}
tool dpkg-deb --version
tool psql --version
for d in /usr/lib/postgresql/*/bin; do
  [ -x "$d/pg_ctl" ] && echo "tool pg_ctl@${d#/usr/lib/postgresql/} $(version "$d/pg_ctl" --version) $d/pg_ctl"
done
tool pg_ctl --version
tool initdb --version
tool docker --version
tool node --version
tool bun --version
tool go version
tool python3 --version
tool git --version
tool gcc --version
tool make --version
tool jq --version
tool gh --version
tool aws --version
tool tar --version
tool zstd --version
tool redis-server --version
tool sudo --version

# Docker, as the jobs that use it do (megpt: seven `services: redis` jobs, one `container:` job, scripts that `docker run`,
# buildx builds): as this user in the docker group, with no sudo and no --privileged, nothing here uses either. Each check
# prints a `docker <check> ok|FAIL` line; a check whose step before it failed prints FAIL "not run", so each line is there.
# The service is the one megpt's `services: redis` jobs start: redis:7-alpine, port 6379 published on every address, reached at
# localhost:6379. The checks are held to DOCKER_BUDGET seconds (a step is cut at what is left of it) and the cleanup after them to
# its own D_CLEAN_CAP, so the section takes at most the two and a few seconds of kill grace, whatever docker does.
# The bounds and the port are the probe's own; a test shortens them (PARITY_DOCKER_BUDGET, PARITY_DOCKER_CLEAN_CAP,
# PARITY_DOCKER_HEALTH_WAIT) and moves the port (PARITY_DOCKER_PORT, as a host may run a redis on 6379).
REDIS_IMAGE=redis:7-alpine
D_PORT=${PARITY_DOCKER_PORT:-6379}
D_CLEAN_CAP=${PARITY_DOCKER_CLEAN_CAP:-45}
DOCKER_BUDGET=${PARITY_DOCKER_BUDGET:-240}
D_HEALTH_WAIT=${PARITY_DOCKER_HEALTH_WAIT:-45}
D_TAG=superci-parity-$$
D_LABEL=superci-parity=$$
D_NET=$D_TAG-net D_REDIS=$D_TAG-redis D_IMG=$D_TAG-build
D_CTX= D_STARTED=
d_ok() { echo "docker $1 ok${2:+ $2}"; }
# d_fail <check> <why>: the why on one line, at most 200 bytes.
d_fail() { echo "docker $1 FAIL $(printf '%s' "$2" | tr '\n\t\r' '   ' | cut -c1-200)"; }
# d_bound <seconds> <command...>: the command, cut at the seconds or at what is left of the budget; 98 when none is left.
d_bound() {
  local n=$1 left=$((D_DEADLINE - SECONDS))
  shift
  [ "$left" -ge 1 ] || return 98
  [ "$n" -le "$left" ] || n=$left
  timeout -k 2 "$n" "$@" < /dev/null
}
# d_why <rc> <output>: why a step failed, for the line.
d_why() {
  case $1 in
    98) echo "the docker checks' ${DOCKER_BUDGET} s budget (or the cleanup's ${D_CLEAN_CAP} s) was spent" ;;
    124 | 137) echo "timed out: ${2:-no output}" ;;
    *) echo "${2:-exit $1, no output}" ;;
  esac
}
# c_bound <seconds> <command...>: d_bound against the cleanup's own deadline.
c_bound() {
  local n=$1 left=$((D_CLEAN_DEADLINE - SECONDS))
  shift
  [ "$left" -ge 1 ] || return 98
  [ "$n" -le "$left" ] || n=$left
  timeout -k 2 "$n" "$@" < /dev/null
}
# d_clean: removes what the checks made, within D_CLEAN_CAP seconds as a whole, and says whether anything of theirs is left: a
# listing that fails or is cut is a failed cleanup, not an empty one.
d_clean() {
  local ids left= out rc what
  D_CLEAN_DEADLINE=$((SECONDS + D_CLEAN_CAP))
  if [ -n "$D_STARTED" ]; then
    ids=$(c_bound 30 docker ps -aq --filter "label=$D_LABEL" 2> /dev/null) && { [ -z "$ids" ] || c_bound 30 docker rm -f -v $ids > /dev/null 2>&1; }
    ids=$(c_bound 30 docker network ls -q --filter "label=$D_LABEL" 2> /dev/null) && { [ -z "$ids" ] || c_bound 30 docker network rm $ids > /dev/null 2>&1; }
    c_bound 30 docker rmi -f "$D_IMG" > /dev/null 2>&1
  fi
  [ -z "$D_CTX" ] || rm -rf "$D_CTX"
  D_CTX=
  if [ -z "$D_STARTED" ]; then d_ok cleanup "nothing was started"; return; fi
  for what in "container:ps -aq --filter label=$D_LABEL" "network:network ls -q --filter label=$D_LABEL" "image:images -q $D_IMG"; do
    # shellcheck disable=SC2086
    out=$(c_bound 30 docker ${what#*:} 2>&1); rc=$?
    if [ $rc != 0 ]; then
      d_fail cleanup "could not list the ${what%%:*}s left ($(d_why $rc "$out" | head -1 | cut -c1-80)); the cleanup is not known to be done"
      D_STARTED=
      return
    fi
    [ -z "$out" ] || left+="$(printf '%s\n' "$out" | sed "s/^/${what%%:*} /")"$'\n'
  done
  if [ -z "$left" ]; then d_ok cleanup; else d_fail cleanup "left behind: $(printf '%s' "$left" | head -5 | paste -sd' ' -)"; fi
  D_STARTED=
}
# d_skip <check...>: the checks that cannot run, as FAIL lines.
d_skip() { local c; for c in "$@"; do d_fail "$c" "not run: $WHY"; done; }
# d_end: the cleanup, and the seconds the section took.
d_end() { d_clean; echo "dockerinfo seconds $((SECONDS - D_T0))"; trap - INT TERM; }
docker_checks() {
  local t out rc st svc line
  D_T0=$SECONDS D_DEADLINE=$((SECONDS + DOCKER_BUDGET))
  trap 'd_clean; exit 130' INT TERM
  # info: the server answers (the first call may start dockerd by its socket).
  out=$(d_bound 40 docker info --format '{{.ServerVersion}}|{{.Driver}}|{{.CgroupDriver}}|{{.CgroupVersion}}' 2>&1); rc=$?
  if [ $rc = 0 ] && [ "$(printf '%s' "$out" | tr -cd '|' | wc -c)" = 3 ]; then
    d_ok info "$(printf '%s' "$out" | cut -d'|' -f1)"
    echo "dockerinfo version $(printf '%s' "$out" | cut -d'|' -f1)"
    echo "dockerinfo storage-driver $(printf '%s' "$out" | cut -d'|' -f2)"
    echo "dockerinfo cgroup-driver $(printf '%s' "$out" | cut -d'|' -f3)"
    echo "dockerinfo cgroup-version $(printf '%s' "$out" | cut -d'|' -f4)"
    # no-sudo: it answered to this user alone, who is not root.
    if [ "$(id -u)" = 0 ]; then d_fail no-sudo "the probe runs as root, so it shows nothing about the runner user"
    else d_ok no-sudo; fi
  else
    WHY="docker info failed"
    d_fail info "$(d_why $rc "$out")"
    if printf '%s' "$out" | grep -qi 'permission denied' && [ "$(id -u)" != 0 ]; then
      if timeout 20 sudo -n docker info > /dev/null 2>&1 < /dev/null; then
        d_fail no-sudo "$(id -un) cannot use the docker socket and only sudo can (is it in the docker group, and was the group's session started after boot.sh added it?)"
      else
        d_fail no-sudo "$(id -un) cannot use the docker socket, and sudo does not help"
      fi
    else
      d_fail no-sudo "not checked: docker info failed"
    fi
    d_skip buildx build pull network port service-healthy service-network service-published
    d_end
    return
  fi
  # buildx, and a build of two lines, no push.
  t=$SECONDS
  if out=$(d_bound 20 docker buildx version 2>&1); then
    d_ok buildx
    echo "dockerinfo buildx $(printf '%s' "$out" | grep -o '[0-9][0-9]*\.[0-9][0-9]*\(\.[0-9][0-9]*\)\?' | head -1)"
    D_CTX=$(mktemp -d)
    printf 'FROM scratch\nCOPY probe.txt /probe.txt\n' > "$D_CTX/Dockerfile"
    echo "superci parity" > "$D_CTX/probe.txt"
    D_STARTED=1
    if out=$(d_bound 90 docker buildx build --progress=plain --load --label "$D_LABEL" -t "$D_IMG" "$D_CTX" 2>&1); then d_ok build "$((SECONDS - t))s"
    else rc=$?; d_fail build "$(d_why $rc "$(printf '%s' "$out" | tail -3)")"; fi
  else
    rc=$?
    WHY="docker buildx is not there"
    d_fail buildx "$(d_why $rc "$out")"
    d_skip build
  fi
  # pull: the registry, apart from the daemon.
  t=$SECONDS
  if out=$(d_bound 90 docker pull -q "$REDIS_IMAGE" 2>&1); then d_ok pull "$REDIS_IMAGE $((SECONDS - t))s"; else
    rc=$?
    WHY="the pull of $REDIS_IMAGE failed"
    d_fail pull "$(d_why $rc "$out")"
    d_skip network port service-healthy service-network service-published
    d_end
    return
  fi
  # A service container as megpt's jobs have one (`services: redis`: redis:7-alpine, ports 6379:6379, a health command): its own
  # network, port 6379 published on every address, waited on until healthy, then reached from a second container on the network
  # and from this host at localhost:6379. A port something else holds is its own check (port): the jobs would fail on it too.
  D_STARTED=1
  if out=$(d_bound 30 docker network create --label "$D_LABEL" "$D_NET" 2>&1); then d_ok network; else
    rc=$?
    WHY="the network was not made"
    d_fail network "$(d_why $rc "$out")"
    d_skip port service-healthy service-network service-published
    d_end
    return
  fi
  t=$SECONDS svc=1 skip=
  if out=$(d_bound 40 docker run -d --name "$D_REDIS" --label "$D_LABEL" --network "$D_NET" --network-alias redis \
    --health-cmd 'redis-cli ping' --health-interval 2s --health-timeout 3s --health-retries 5 -p "$D_PORT:6379" "$REDIS_IMAGE" 2>&1); then
    d_ok port "$D_PORT"
    st=none
    until [ "$st" = healthy ]; do
      [ "$((SECONDS - t))" -lt "$D_HEALTH_WAIT" ] || break
      st=$(d_bound 10 docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}no-health{{end}}' "$D_REDIS" 2>&1)
      rc=$?
      [ $rc != 98 ] || { st="the docker checks' ${DOCKER_BUDGET} s budget was spent"; break; }
      [ $rc = 0 ] || st=none
      [ "$st" != unhealthy ] || break
      [ "$st" = healthy ] || sleep 1
    done
    if [ "$st" = healthy ]; then d_ok service-healthy "$((SECONDS - t))s"; else
      svc=0 skip="service-network service-published"
      WHY="the service never became healthy"
      d_fail service-healthy "not healthy after $((SECONDS - t)) s (it waits ${D_HEALTH_WAIT}): $(printf '%s' "$st" | head -1)"
    fi
  else
    rc=$?
    svc=0
    if printf '%s' "$out" | grep -qiE 'address already in use|port is already allocated|failed to bind'; then
      WHY="the port $D_PORT is not free"
      d_fail port "$D_PORT is in use (a services: redis job publishes it): $(printf '%s' "$out" | tr '\n' ' ' | tail -c 110)"
      skip="service-healthy service-network service-published"
    else
      WHY="the service did not start"
      d_fail port "not run: $WHY"
      d_fail service-healthy "docker run -d: $(d_why $rc "$out")"
      skip="service-network service-published"
    fi
  fi
  if [ "$svc" = 1 ]; then
    # From a second container on the network, by the service's alias.
    if out=$(d_bound 30 docker run --rm --label "$D_LABEL" --network "$D_NET" "$REDIS_IMAGE" redis-cli -h redis ping 2>&1) && [ "$out" = PONG ]; then d_ok service-network; else
      rc=$?
      d_fail service-network "redis-cli -h redis ping from a second container: $(d_why $rc "${out:-no answer}")"
    fi
    # From this host, to the published port, as the job's steps do: localhost:6379.
    line=$(d_bound 10 bash -c 'exec 3<>"/dev/tcp/localhost/$1" || exit 1; printf "PING\r\n" >&3; IFS= read -r -t 5 l <&3; printf "%s" "$l" | tr -d "\r"' _ "$D_PORT" 2> /dev/null)
    if [ "$line" = +PONG ]; then d_ok service-published "localhost:$D_PORT"; else
      d_fail service-published "PING to localhost:$D_PORT: ${line:-no answer}"
    fi
  else
    # shellcheck disable=SC2086
    d_skip $skip
  fi
  d_end
}
WHY=
docker_checks
exit 0
