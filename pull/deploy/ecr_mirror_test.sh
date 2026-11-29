#!/bin/bash
# ecr-mirror.sh against the fake aws (testdata/ecr/aws): from nothing, its dry run prints the rules, template, repositories,
# lifecycles and the role's statements to add, and the exact calls, and writes nothing; --apply makes exactly those calls and reads
# them back; a second run has nothing to do; it changes only what differs, refuses what it must not change, and stops at another
# account. Run by ecr_test.go; needs bash and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export FAKE_AWS=$T/aws PATH=$here/testdata/ecr:$PATH
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
show() { echo "$out" | tail -"${1:-8}" | sed 's/^/      /'; }
WRITE='(create|update|put)-|put-role-policy'
writes() { grep -cE " ($WRITE)" "$FAKE_AWS/calls.log"; }
world() { rm -rf "$FAKE_AWS"; mkdir -p "$FAKE_AWS"; : > "$FAKE_AWS/calls.log"; [ $# = 0 ] || python3 -I -c "$1" "$FAKE_AWS/world.json"; }
W=$here/ecr-mirror.sh
LC=$(python3 -I -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(",", ":"), sort_keys=True))' "$here/ecr-lifecycle.json")

world
out=$(bash "$W" 2>&1); rc=$?
for r in us-east-1 us-east-2; do
  sed -n "/^$r\$/,/^us-east-2\$\|^role/p" <<< "$out" | grep -q '^  + pull-through rule ecr-public -> public.ecr.aws' || rc=1
done
[ $rc = 0 ] && grep -q '^  + creation template ecr-public/: for PULL_THROUGH_CACHE, MUTABLE, AES256' <<< "$out" &&
  [ "$(grep -c '^  + repository dockerhub/' <<< "$out")" = 6 ] && [ "$(grep -c '^  + lifecycle dockerhub/' <<< "$out")" = 6 ] &&
  grep -qF "lifecycle (ecr-lifecycle.json, the template's and each repository's): $LC" <<< "$out"
check $? "the dry run prints, per region, the rule, the template and the three repositories with their lifecycle"; [ $? = 0 ] || show 30
grep -q '^  + EcrToken: {"Action":"ecr:GetAuthorizationToken","Effect":"Allow","Resource":"\*","Sid":"EcrToken"}' <<< "$out" &&
  grep -qF 'ecr:GetAuthorizationToken has no resource-level permission: AWS accepts it only on "*"' <<< "$out" &&
  grep -q '^  + EcrRead: ' <<< "$out" && grep -q '^  + EcrPullThrough: {"Action":\["ecr:BatchImportUpstreamImage","ecr:CreateRepository"\]' <<< "$out"
check $? "and the policy's three statements to add, with why the token's is on \"*\""
grep -q '^writes, in this order (17):' <<< "$out" && grep -q '^  aws --profile ci-runners iam put-role-policy --role-name superci-pull-cache-machine --policy-name ecr-mirror --policy-document file://' <<< "$out"
check $? "and the 17 calls --apply would make, the policy last"
[ "$(writes)" = 0 ] && grep -q '^dry run: nothing written' <<< "$out" && [ "$(grep -vcE ' (describe-|get-)' "$FAKE_AWS/calls.log")" = 0 ]
check $? "and writes nothing"
echo "$out" > "$T/dry-run.txt"

# The calls --apply makes are exactly the dry run's list, in its order.
grep '^  aws --profile ci-runners ' "$T/dry-run.txt" | sed 's/^  aws --profile ci-runners //' > "$T/listed"
out=$(bash "$W" --apply 2>&1); rc=$?
grep -E " ($WRITE)" "$FAKE_AWS/calls.log" | sed 's/^--profile ci-runners //' > "$T/made"
python3 -I - "$T/listed" "$T/made" << 'PY'
import shlex, sys
listed = [shlex.split(l) for l in open(sys.argv[1]) if l.strip()]
made = [l.split() for l in open(sys.argv[2]) if l.strip()]
# calls.log joins the arguments with spaces, so compare word lists with the listed arguments split the same way
sys.exit(0 if [" ".join(a).split() for a in listed] == made else 1)
PY
[ $? = 0 ] && [ $rc = 0 ] && [ "$(writes)" = 17 ] && grep -q '^read back: the rules, template, repositories, lifecycles' <<< "$out"
check $? "--apply makes exactly the dry run's 17 calls, in its order, and reads them back"; [ $rc = 0 ] || show
head -1 "$T/made" | grep -q '^ecr create-repository-creation-template --region us-east-1 ' && sed -n 2p "$T/made" | grep -q '^ecr create-pull-through-cache-rule --region us-east-1 --ecr-repository-prefix ecr-public --upstream-registry-url public.ecr.aws$'
check $? "the template is made before the rule, so the first repository a pull makes takes the lifecycle"
python3 -I - "$FAKE_AWS/world.json" "$here/ecr-machine-policy.json" << 'PY'
import json, sys
w, want = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
for r in ("us-east-1", "us-east-2"):
    assert w[r]["rules"] == [{"ecrRepositoryPrefix": "ecr-public", "upstreamRegistryUrl": "public.ecr.aws", "registryId": "243891825325"}], w[r]["rules"]
    assert sorted(w[r]["repos"]) == ["dockerhub/chromedp/headless-shell", "dockerhub/moby/buildkit", "dockerhub/oven/bun"], w[r]["repos"]
    assert all(v["imageTagMutability"] == "MUTABLE" and v["encryptionType"] == "AES256" and "sinceImagePulled" in v["lifecycle"] for v in w[r]["repos"].values())
assert w["iam"]["policies"] == {"ecr-mirror": want}, w["iam"]
PY
check $? "both regions hold the rule and the three repositories, and the role the policy, named ecr-mirror"

: > "$FAKE_AWS/calls.log"
out=$(bash "$W" 2>&1); rc=$?
[ $rc = 0 ] && [ "$(writes)" = 0 ] && grep -q '^nothing to do' <<< "$out" && ! grep -q '^  [+~-] ' <<< "$out"
check $? "a second run finds everything in place and writes nothing"; [ $rc = 0 ] || show
out=$(bash "$W" --apply 2>&1); [ $? = 0 ] && [ "$(writes)" = 0 ]; check $? "and so does a second --apply"

# A repository the rule made at a pull before the template (no lifecycle), a policy statement changed by hand, and a repository whose
# tags were made immutable: each is put right alone.
python3 -I -c '
import json, sys
w = json.load(open(sys.argv[1]))
w["us-east-2"]["repos"]["ecr-public/docker/library/redis"] = {"imageTagMutability": "MUTABLE", "encryptionType": "AES256"}
w["us-east-1"]["repos"]["dockerhub/oven/bun"]["imageTagMutability"] = "IMMUTABLE"
p = w["iam"]["policies"]["ecr-mirror"]
p["Statement"] = [dict(s, Action="ecr:BatchGetImage") if s["Sid"] == "EcrRead" else s for s in p["Statement"]]
json.dump(w, open(sys.argv[1], "w"))' "$FAKE_AWS/world.json"
: > "$FAKE_AWS/calls.log"
out=$(bash "$W" 2>&1); rc=$?
[ $rc = 0 ] && grep -q '^writes, in this order (3):' <<< "$out" && grep -q '^  + lifecycle ecr-public/docker/library/redis$' <<< "$out" &&
  grep -q '^  ~ repository dockerhub/oven/bun tags: IMMUTABLE -> MUTABLE' <<< "$out" && grep -q '^  ~ EcrRead:' <<< "$out" &&
  grep -q '      live {"Action":"ecr:BatchGetImage"' <<< "$out" && [ "$(writes)" = 0 ]
check $? "a drifted repository, lifecycle and statement are printed, live against file, and the dry run writes nothing"; [ $rc = 0 ] || show 20
out=$(bash "$W" --apply 2>&1); rc=$?
[ $rc = 0 ] && [ "$(writes)" = 3 ] && grep -q 'put-lifecycle-policy --region us-east-2 --repository-name ecr-public/docker/library/redis' "$FAKE_AWS/calls.log" &&
  grep -q 'put-image-tag-mutability --region us-east-1 --repository-name dockerhub/oven/bun --image-tag-mutability MUTABLE' "$FAKE_AWS/calls.log" && grep -q 'put-role-policy' "$FAKE_AWS/calls.log"
check $? "and --apply makes those three writes and no other"; [ $rc = 0 ] || show

touch "$FAKE_AWS/lifecycle-drops"
python3 -I -c 'import json,sys; w=json.load(open(sys.argv[1])); w["us-east-1"]["repos"]["dockerhub/moby/buildkit"]["lifecycle"]=None; json.dump(w, open(sys.argv[1], "w"))' "$FAKE_AWS/world.json"
out=$(bash "$W" --apply 2>&1); rc=$?
[ $rc != 0 ] && grep -q 'read back: the live state still differs' <<< "$out" && grep -q '^  + lifecycle dockerhub/moby/buildkit$' <<< "$out"
check $? "a write that did not take fails the read-back, naming what still differs"; [ $rc != 0 ] || show
rm -f "$FAKE_AWS/lifecycle-drops"

# Refusals: each writes nothing, in a dry run and with --apply.
refuses() { local name=$1 want=$2 setup=$3
  for mode in "" --apply; do
    world "$setup"
    out=$(bash "$W" $mode 2>&1); local rc=$?
    [ $rc != 0 ] && grep -qF -- "$want" <<< "$out" && [ "$(writes)" = 0 ]; check $? "$name${mode:+ (--apply)}: refuses and writes nothing"; [ $rc != 0 ] || show
  done; }
refuses "a rule ecr-public with another upstream" "the pull-through rule ecr-public reads registry-1.docker.io" \
  'import json,sys; json.dump({"us-east-2": {"rules": [{"ecrRepositoryPrefix": "ecr-public", "upstreamRegistryUrl": "registry-1.docker.io"}]}}, open(sys.argv[1], "w"))'
refuses "a rule ecr-public with a credential" "with arn:aws:secretsmanager" \
  'import json,sys; json.dump({"us-east-1": {"rules": [{"ecrRepositoryPrefix": "ecr-public", "upstreamRegistryUrl": "public.ecr.aws", "credentialArn": "arn:aws:secretsmanager:us-east-1:243891825325:secret:ecr-pullthroughcache/x"}]}}, open(sys.argv[1], "w"))'
refuses "a repository encrypted with KMS" "repository dockerhub/oven/bun is encrypted with KMS" \
  'import json,sys; json.dump({"us-east-1": {"repos": {"dockerhub/oven/bun": {"imageTagMutability": "MUTABLE", "encryptionType": "KMS"}}}}, open(sys.argv[1], "w"))'
refuses "no machine role" "there is no role superci-pull-cache-machine" \
  'import json,sys; json.dump({"iam": {"role": False, "policies": {}}}, open(sys.argv[1], "w"))'

world; echo 060795898020 > "$FAKE_AWS/account"
out=$(bash "$W" --apply 2>&1); rc=$?
[ $rc != 0 ] && grep -q 'refusing: account 060795898020 is not ci-runners' <<< "$out" && [ "$(grep -vc 'sts get-caller-identity' "$FAKE_AWS/calls.log")" = 0 ]
check $? "another account's credentials: refused at sts, nothing else called"
for bad in --dry-run "--apply --apply" -x; do
  world; out=$(bash "$W" $bad 2>&1); [ $? = 2 ] && grep -q usage: <<< "$out" && [ ! -s "$FAKE_AWS/calls.log" ]; check $? "usage on '$bad', before any call"
done
exit $failed
