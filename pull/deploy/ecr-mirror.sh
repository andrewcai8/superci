#!/bin/bash
# Puts in place, in ci-runners' ECR in us-east-1 and us-east-2, what the machines' Docker Hub mirror (pull/cache/internal/registry)
# reads, and the machine role's right to read it:
#
#   - a pull-through cache rule, prefix ecr-public, upstream public.ecr.aws: ECR Public's copy of Docker's official images
#     (node, golang, swift, python, alpine, debian, ubuntu, rust, redis, ...), which needs no credential, so no secret;
#   - a repository creation template for that prefix, so each repository the rule creates at a first pull takes
#     ecr-lifecycle.json (an image no machine pulled for 30 days expires) with tags MUTABLE (the rule refreshes a tag from
#     upstream) and AES256; it sets no tags and no role, which a template needs only for tags or KMS;
#   - a private repository dockerhub/<name> for each name in ecr-images.txt (the images not on ECR Public, which
#     ecr-sync.sh copies by digest), with the same lifecycle; and the same lifecycle on every repository under ecr-public/
#     and dockerhub/ that has another;
#   - the inline policy ecr-mirror on the role superci-pull-cache-machine, which is ecr-machine-policy.json: the token,
#     the three reads on ecr-public/docker/library/* and dockerhub/*, and BatchImportUpstreamImage and CreateRepository
#     (what a first pull through a rule needs) on ecr-public/docker/library/* only, the one path the mirror maps. ecr:GetAuthorizationToken is on "*" because AWS has no resource-level
#     permission for it; the token opens only what the other statements grant. The role's other inline policy
#     (superci-pull-cache-machine) is pull/cache/deploy/up.sh's, which every cache release puts again, so this one is a
#     policy of its own and up.sh never overwrites it.
#
# Without --apply it reads the live state, prints each difference (the rules, templates, repositories and lifecycles per
# region, and the policy's statements, + to add, ~ to change, = in place) and the exact calls that would remove them, and
# writes nothing. With --apply it makes those calls in that order (the template before the rule, the role's policy last),
# then reads everything again and fails unless nothing differs. Run again at will: what is in place is left alone. It never
# deletes: a rule with another upstream or a credential, or a repository with other encryption, is refused, writing nothing.
#
#   pull/deploy/ecr-mirror.sh             the dry run
#   pull/deploy/ecr-mirror.sh --apply     the writes, then the read-back
set -euo pipefail
APPLY=0
case "${1:-}" in "") ;; --apply) APPLY=1 ;; *) echo "usage: $0 [--apply]" >&2; exit 2 ;; esac
[ $# -le 1 ] || { echo "usage: $0 [--apply]" >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
. "$here/account-lib.sh"
A="aws --profile ci-runners"
require_ci_runners
REGIONS="us-east-1 us-east-2"
ROLE=superci-pull-cache-machine
POLICY=ecr-mirror
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
lib() { without_aws_env python3 -I "$here/ecr-lib.py" "$@"; }
lib images "$here/ecr-images.txt" > /dev/null

# read <dir>: the live state as ecr-lib.py's plan reads it. A missing policy, role or lifecycle is an empty file; any other error stops.
read_live() {
  local d=$1 r n err
  mkdir -p "$d"
  for r in $REGIONS; do
    $A ecr describe-pull-through-cache-rules --region "$r" --output json > "$d/rules-$r.json"
    $A ecr describe-repository-creation-templates --region "$r" --output json > "$d/templates-$r.json"
    $A ecr describe-repositories --region "$r" --output json > "$d/repos-$r.json"
    for n in $(lib scope "$d/repos-$r.json"); do
      if ! $A ecr get-lifecycle-policy --region "$r" --repository-name "$n" --output json > "$d/lifecycle-$r-${n//\//%}.json" 2> "$d/err"; then
        grep -q LifecyclePolicyNotFoundException "$d/err" || { cat "$d/err" >&2; return 1; }
        : > "$d/lifecycle-$r-${n//\//%}.json"
      fi
    done
  done
  for what in role iam; do
    if [ $what = role ]; then $A iam get-role --role-name $ROLE --output json > "$d/role.json" 2> "$d/err" && continue
    else $A iam get-role-policy --role-name $ROLE --policy-name $POLICY --query PolicyDocument --output json > "$d/iam.json" 2> "$d/err" && continue; fi
    grep -q NoSuchEntity "$d/err" || { cat "$d/err" >&2; return 1; }
    : > "$d/$what.json"
  done
}

read_live "$tmp/live"
rc=0; lib plan "$tmp/live" "$here" "$tmp/writes" || rc=$?
case $rc in
  0) ;;
  4) echo "nothing to do: the rules, template, repositories, lifecycles and the role's ecr-mirror policy are in place"; exit 0 ;;
  *) echo "refused: nothing written" >&2; exit 1 ;;
esac
n=$(wc -l < "$tmp/writes")
echo "writes, in this order ($n):"
sed "s|^|  $A |" "$tmp/writes"
if [ $APPLY = 0 ]; then
  echo "dry run: nothing written; $0 --apply makes these $n writes and reads everything back"
  exit 0
fi
while IFS= read -r call; do
  eval "$A $call" > /dev/null
done < "$tmp/writes"
echo "wrote $n; reading back"
read_live "$tmp/back"
rc=0; lib plan "$tmp/back" "$here" "$tmp/again" > "$tmp/back.txt" || rc=$?
if [ $rc != 4 ]; then
  cat "$tmp/back.txt"
  echo "read back: the live state still differs from the files after the writes (above)" >&2
  exit 1
fi
echo "read back: the rules, template, repositories, lifecycles and the role's ecr-mirror policy are in place"
