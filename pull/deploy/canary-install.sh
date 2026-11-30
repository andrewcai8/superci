#!/bin/bash
# Installs the canary (tools/gate/canaryd.py and its units) on the listener from the release in its bucket, as root: release.sh runs it
# after each restart, listener-boot.sh at each boot, so a replaced instance runs the same. Every file is fetched only with the sha256
# the bucket's bin/RELEASE.json names; each lands by rename, so a tick running now finishes on the files it started with. The timers
# start (enable --now); one observation runs at once, so verify-release.sh reads a fresh state. The state (/var/lib/superci-canary)
# is never touched here.
#
#   canary-install.sh <bucket>
set -euo pipefail
B=${1:?bucket}
ROOT=${CANARY_ROOT:-}                    # tests: a directory standing in for /
PY=${CANARY_PYTHON:-/usr/bin/python3.12} # the machines' python3, as build.sh's tests run under (the host's own is 3.9)
O=$ROOT/opt/superci-canary
UNITS="superci-canary.service superci-canary.timer superci-canary-observe.service superci-canary-observe.timer superci-canary-probe.service superci-canary-ready.service superci-canary-ready.timer"
TOOLS="tools/gate/canary.sh tools/gate/canaryd.py tools/gate/gate.py tools/gate/keymap.py tools/gate/readmodel.py tools/gate/keys.json tools/gate/coroute.json tools/gate/measure_only.json tools/gate/coroute.py tools/gate/ready.py tools/gate/stallrep.py tools/cost/costline.py tools/timeline/timeline.py tools/timeline/apptoken.py"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
aws s3 cp --quiet "s3://$B/bin/RELEASE.json" "$tmp/RELEASE.json"
fetch() { # key: s3://$B/<key> into $tmp/<key>, refused unless its sha256 is RELEASE.json's
  local want got
  want=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["sha256"].get(sys.argv[2], ""))' "$tmp/RELEASE.json" "$1")
  [ -n "$want" ] || { echo "refusing: bin/RELEASE.json names no $1" >&2; return 1; }
  mkdir -p "$(dirname "$tmp/$1")"
  aws s3 cp --quiet "s3://$B/$1" "$tmp/$1"
  got=$(sha256sum < "$tmp/$1" | cut -d' ' -f1)
  [ "$got" = "$want" ] || { echo "refusing: s3://$B/$1 has sha256 $got, bin/RELEASE.json says $want" >&2; return 1; }
}
for k in $TOOLS deploy/canary-aws-config; do fetch "$k"; done
for u in $UNITS; do fetch "deploy/$u"; done
put() { install -D -m "$1" "$2" "$3.new" && mv -f "$3.new" "$3"; } # mode, source, destination: a new file, renamed in place
# canary.sh reads SUPERCI_JOBS with jq and writes it with gh; gate.py runs under the machines' python3.
missing=()
for p in jq gh "${PY##*/}"; do rpm -q "$p" > /dev/null 2>&1 || missing+=("$p"); done
if [ ${#missing[@]} -gt 0 ]; then
  [[ " ${missing[*]} " != *" gh "* ]] || dnf config-manager --add-repo https://cli.github.com/packages/rpm/gh-cli.repo
  dnf install -y -q "${missing[@]}"
fi
for k in $TOOLS; do put 755 "$tmp/$k" "$O/$k"; done
put 644 "$tmp/deploy/canary-aws-config" "$O/aws-config"
mkdir -p "$O/bin"
ln -sfn "$PY" "$O/bin/python3"
for u in $UNITS; do put 644 "$tmp/deploy/$u" "$ROOT/etc/systemd/system/$u"; done
systemctl daemon-reload
systemctl enable --now superci-canary-observe.timer superci-canary.timer
systemctl enable --now superci-canary-ready.timer
systemctl start superci-canary-observe.service
echo "canary installed from s3://$B ($(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["commit"])' "$tmp/RELEASE.json"))"
