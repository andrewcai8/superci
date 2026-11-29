#!/bin/bash
# ecr-sync.sh against the fake aws, go and crane (testdata/ecr): its dry run copies nothing; --apply copies each pinned image by
# digest into both regions and reads tag and digest back; a re-run copies nothing; a copy that lands at another digest fails; a
# crane module with another hash, a bad list line, a missing repository and another account are refused; ECR's password is never
# printed and its login is gone at exit. Run by ecr_test.go; needs bash and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export FAKE_AWS=$T/aws PATH=$here/testdata/ecr:$PATH
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
show() { echo "$out" | tail -"${1:-8}" | sed 's/^/      /'; }
copies() { grep -c '^crane copy ' "$FAKE_AWS/calls.log"; }
# The world: both regions hold the three repositories ecr-mirror.sh makes, empty.
world() { rm -rf "$FAKE_AWS"; mkdir -p "$FAKE_AWS"; : > "$FAKE_AWS/calls.log"
  python3 -I -c 'import json,sys; r={"repos": {n: {"imageTagMutability": "MUTABLE", "encryptionType": "AES256"} for n in ("dockerhub/oven/bun", "dockerhub/chromedp/headless-shell", "dockerhub/moby/buildkit")}}; json.dump({"us-east-1": r, "us-east-2": r}, open(sys.argv[1], "w"))' "$FAKE_AWS/world.json"; }
S=$here/ecr-sync.sh
N=$(python3 -I "$here/ecr-lib.py" images "$here/ecr-images.txt" | wc -l)

world
out=$(bash "$S" 2>&1); rc=$?
[ $rc = 0 ] && [ "$(copies)" = 0 ] && [ "$(grep -c '^+ ' <<< "$out")" = $((2 * N)) ] && grep -q "^dry run: nothing copied; $((2 * N)) to copy" <<< "$out" &&
  grep -q '^+ us-east-2 dockerhub/oven/bun:1.4.3: docker.io/oven/bun@sha256:ec06c3b6cea04192ae6770c434f668ca41d343ad19fa6472216c7b48be39c598 (ECR has nothing)' <<< "$out"
check $? "the dry run lists each of the $N pins in both regions and copies nothing"; [ $rc = 0 ] || show
echo "$out" > "$T/dry-run.txt"
grep -q 'go mod download -json github.com/google/go-containerregistry@v0.22.1 GOFLAGS= GONOSUMDB= GOSUMDB=sum.golang.org' "$FAKE_AWS/calls.log" && grep -q '^go install github.com/google/go-containerregistry/cmd/crane@v0.22.1' "$FAKE_AWS/calls.log"
check $? "crane is the pinned module, installed with the checksum database on and the caller's GOFLAGS off"

out=$(GOFLAGS=-insecure GONOSUMDB='*' bash "$S" --apply 2>&1); rc=$?
[ $rc = 0 ] && [ "$(copies)" = $((2 * N)) ] && grep -q "^done: $((2 * N)) copied and read back" <<< "$out"
check $? "--apply copies each pin into both regions and reads it back"; [ $rc = 0 ] || show
grep -q '^crane copy index.docker.io/oven/bun@sha256:ec06c3b6cea04192ae6770c434f668ca41d343ad19fa6472216c7b48be39c598 243891825325.dkr.ecr.us-east-1.amazonaws.com/dockerhub/oven/bun:1.4.3$' "$FAKE_AWS/calls.log" &&
  grep -q '^crane copy index.docker.io/moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c 243891825325.dkr.ecr.us-east-2.amazonaws.com/dockerhub/moby/buildkit:buildx-stable-1$' "$FAKE_AWS/calls.log" &&
  grep -q '^crane digest 243891825325.dkr.ecr.us-east-1.amazonaws.com/dockerhub/oven/bun@sha256:ec06c3b6' "$FAKE_AWS/calls.log"
check $? "each copy is from Docker Hub by digest to the region's dockerhub/<name>:<tag>, then read back by tag and by digest"
! grep -q 'not-to-be-printed' <<< "$out$(cat "$FAKE_AWS/calls.log" "$T/dry-run.txt")" && [ -n "$(cat "$FAKE_AWS/docker-config")" ] && [ ! -e "$(cat "$FAKE_AWS/docker-config")" ]
check $? "ECR's password is in no output or log, and the login's directory is gone at exit"

: > "$FAKE_AWS/calls.log"
out=$(bash "$S" --apply 2>&1); rc=$?
[ $rc = 0 ] && [ "$(copies)" = 0 ] && [ "$(grep -c '^= ' <<< "$out")" = $((2 * N)) ] && grep -q '^done: 0 copied' <<< "$out"
check $? "a re-run finds every pin in place and copies nothing"; [ $rc = 0 ] || show

world; touch "$FAKE_AWS/crane-corrupt"
out=$(bash "$S" --apply 2>&1); rc=$?
[ $rc != 0 ] && grep -q 'ECR answers sha256:0000000000000000000000000000000000000000000000000000000000000000 for the tag' <<< "$out" && [ "$(copies)" = 1 ]
check $? "a copy that lands at another digest fails at once"; [ $rc != 0 ] || show

world
out=$(FAKE_GO_SUM=h1:tampered= bash "$S" --apply 2>&1); rc=$?
[ $rc != 0 ] && grep -q 'has hash h1:tampered=, not h1:RZuu' <<< "$out" && ! grep -q '^go install\|^crane' "$FAKE_AWS/calls.log"
check $? "a crane module with another hash is refused before it is built"; [ $rc != 0 ] || show

world; python3 -I -c 'import json,sys; w=json.load(open(sys.argv[1])); w["us-east-2"]["repos"].pop("dockerhub/moby/buildkit"); json.dump(w, open(sys.argv[1], "w"))' "$FAKE_AWS/world.json"
out=$(bash "$S" --apply 2>&1); rc=$?
[ $rc != 0 ] && grep -q 'refusing: no repository dockerhub/moby/buildkit in us-east-2: run pull/deploy/ecr-mirror.sh' <<< "$out"
check $? "a repository ecr-mirror.sh has not made is refused"; [ $rc != 0 ] || show

cp -r "$here" "$T/deploy"
for bad in "oven/bun 1.4.3" "library/redis 7 sha256:$(printf '%064d' 1)" "oven/bun 1.4.3 sha256:ABC" "oven/bun 1.4.3 sha256:ec06c3b6cea04192ae6770c434f668ca41d343ad19fa6472216c7b48be39c598"; do
  world; cp "$here/ecr-images.txt" "$T/deploy/ecr-images.txt"; echo "$bad" >> "$T/deploy/ecr-images.txt"
  out=$(bash "$T/deploy/ecr-sync.sh" --apply 2>&1); rc=$?
  [ $rc != 0 ] && grep -q 'ecr-images.txt:[0-9]*: ' <<< "$out" && [ "$(grep -vc 'sts get-caller-identity' "$FAKE_AWS/calls.log")" = 0 ]
  check $? "the list line '$bad' is refused, naming its line, before any other call"; [ $rc != 0 ] || show
done

world; echo 060795898020 > "$FAKE_AWS/account"
out=$(bash "$S" --apply 2>&1); rc=$?
[ $rc != 0 ] && grep -q 'refusing: account 060795898020 is not ci-runners' <<< "$out" && [ "$(grep -vc 'sts get-caller-identity' "$FAKE_AWS/calls.log")" = 0 ]
check $? "another account's credentials: refused at sts, nothing else called"
exit $failed
