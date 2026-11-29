#!/bin/bash
# Copies each image ecr-images.txt pins (<Docker Hub name> <tag> <digest>) from Docker Hub into dockerhub/<name>:<tag> in
# ci-runners' ECR in us-east-1 and us-east-2, by digest: the copy is the image index and every image it names, byte for byte, so
# <name>@<digest> resolves in ECR as it does on Docker Hub. After each copy it reads the tag and the digest back from ECR and
# fails unless both are the pinned digest. An image already there under that tag at that digest is left alone, so a re-run
# copies only what changed. Run it on each version bump (after ecr-mirror.sh, which makes the repository of a new name).
#
# It reads Docker Hub anonymously, a few manifest reads per image from this one machine, and writes ECR with the operator's
# ci-runners rights; the machines never hold either. The copy is crane (github.com/google/go-containerregistry), built here
# with `go install` at CRANE_VERSION, refusing a module whose hash is not CRANE_SUM (Go's checksum database checks it too), so
# no daemon is needed. ECR's login lives in a temporary DOCKER_CONFIG that is removed at exit, and is never printed.
#
#   pull/deploy/ecr-sync.sh            the dry run: what is in ECR, and what would be copied
#   pull/deploy/ecr-sync.sh --apply    the copies, each read back
set -euo pipefail
APPLY=0
case "${1:-}" in "") ;; --apply) APPLY=1 ;; *) echo "usage: $0 [--apply]" >&2; exit 2 ;; esac
[ $# -le 1 ] || { echo "usage: $0 [--apply]" >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
. "$here/account-lib.sh"
A="aws --profile ci-runners"
require_ci_runners
REGIONS="us-east-1 us-east-2"
CRANE_MODULE=github.com/google/go-containerregistry
CRANE_VERSION=v0.22.1
CRANE_SUM=h1:RZuuSYhTvlDvtsK+NkutoCZ//C0X2ebLK8X8l3ULs84=
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
list=$(without_aws_env python3 -I "$here/ecr-lib.py" images "$here/ecr-images.txt")

# crane, from the module at its pinned version and hash, with none of the caller's Go settings that would skip the check.
gox() { without_aws_env env GOFLAGS= GONOSUMDB= GONOSUMCHECK= GOINSECURE= GOPRIVATE= GOSUMDB=sum.golang.org GOTOOLCHAIN=local GOBIN="$tmp/bin" go "$@"; }
sum=$(gox mod download -json "$CRANE_MODULE@$CRANE_VERSION" | without_aws_env python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("Sum", ""))')
[ "$sum" = "$CRANE_SUM" ] || { echo "refusing: $CRANE_MODULE@$CRANE_VERSION has hash ${sum:-none}, not $CRANE_SUM" >&2; exit 1; }
gox install "$CRANE_MODULE/cmd/crane@$CRANE_VERSION"
crane() { without_aws_env env DOCKER_CONFIG="$tmp/docker" "$tmp/bin/crane" "$@"; }
install -d -m 700 "$tmp/docker"

todo=0
for r in $REGIONS; do
  reg=$CI_RUNNERS_ACCOUNT.dkr.ecr.$r.amazonaws.com
  $A ecr get-login-password --region "$r" | crane auth login "$reg" -u AWS --password-stdin > /dev/null
  while read -r -u 3 name tag digest; do
    repo=dockerhub/$name
    $A ecr describe-repositories --region "$r" --repository-names "$repo" --output json > /dev/null 2>&1 ||
      { echo "refusing: no repository $repo in $r: run pull/deploy/ecr-mirror.sh (--apply) first" >&2; exit 1; }
    have=$(crane digest "$reg/$repo:$tag" 2> /dev/null || :)
    if [ "$have" = "$digest" ]; then
      echo "= $r $repo:$tag is $digest"
      continue
    fi
    todo=$((todo + 1))
    echo "+ $r $repo:$tag: docker.io/$name@$digest (ECR has ${have:-nothing})"
    [ $APPLY = 1 ] || continue
    crane copy "index.docker.io/$name@$digest" "$reg/$repo:$tag"
    by_tag=$(crane digest "$reg/$repo:$tag" || :); by_digest=$(crane digest "$reg/$repo@$digest" || :)
    [ "$by_tag" = "$digest" ] && [ "$by_digest" = "$digest" ] ||
      { echo "copy of $name@$digest to $r: ECR answers $by_tag for the tag and $by_digest for the digest" >&2; exit 1; }
    echo "  copied; ECR answers $digest for $repo:$tag and $repo@$digest"
  done 3<<< "$list"
done
if [ $APPLY = 0 ]; then
  echo "dry run: nothing copied; $todo to copy ($0 --apply)"
else
  echo "done: $todo copied and read back"
fi
