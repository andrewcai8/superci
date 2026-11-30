#!/bin/bash
# Releases the listener tree of a release directory (build.sh; see release-lib.sh): writes its bin/RELEASE.json
# (manifest.sh, which refuses a commit not on andrewcai8/superci main and any file that is not the commit's), boots the
# commit's machine and refuses unless its job environment is Blacksmith's (parity.sh; PARITY_SKIP=<reason> skips it and
# RELEASE.json records why), checks the launch templates (templates.sh; TEMPLATES_SKIP=<reason> skips it and RELEASE.json
# records why), checks the override config with the new binary on the listener, warns when the image's action archive list lacks a pin megpt-mono's workflows use (actions-drift.sh), uploads the tree to the
# release bucket from the directory (RELEASE.json last), installs the binary on the listener only if its sha256 is the
# manifest's, restarts it, retires the launch templates the release leaves behind (templates.sh retire: the hibernated pool's template of a type
# that left its size; TEMPLATES_SKIP skips it), and ends with verify-release.sh listener, failing if that fails. The instance fetches the
# same files at boot, so a replacement runs the same. After the restart it installs the canary (deploy/canary-install.sh: canaryd.py and its
# timers) on the listener, and refuses before any upload when the listener's role lacks listener-policy.json's Canary statements (canary-iam.sh
# puts them) or, by IAM's simulator, may not write a lost job's tags (canary-iam.sh --also TagAMachineIssuedOrNoticed puts them). A rollback is a release of an older commit of main: build.sh <dir> <commit>, then this.
#
#   pull/deploy/release.sh <release directory> pull/deploy/ssh.sh
set -euo pipefail
DIR=${1:?release directory built by build.sh}
SSH=${2:?ssh command for the listener, e.g. pull/deploy/ssh.sh}
here=$(cd "$(dirname "$0")" && pwd)
. "$here/account-lib.sh"
A="aws --profile ci-runners"
require_ci_runners
# TEMPLATES_SKIP set to nothing is a mistake, not a reason: refused before anything runs.
if [ -n "${TEMPLATES_SKIP+set}" ] && [ -z "${TEMPLATES_SKIP//[[:space:]]/}" ]; then
  echo "refusing: TEMPLATES_SKIP needs a reason (TEMPLATES_SKIP=<reason>), or unset it to run the launch template check" >&2; exit 1
fi
. "$here/release-lib.sh"
B=s3://$LISTENER_BUCKET
T=$DIR/listener
# The listener refuses to start without its claims bucket (claims.go), so a release before up.sh made it is an outage.
$A s3api get-bucket-policy --bucket superci-pull-claims-243891825325 --query Policy --output text | grep -q if-none-match || { echo "refusing: the claims bucket or its policy is missing; run pull/deploy/up.sh first" >&2; exit 1; }
# The canary reads CloudWatch and Logs Insights and keeps its state in the release bucket with the listener's role: a role without the
# Canary statements would run a canary that never checks. canary-iam.sh puts them (and up.sh, which puts the whole of listener-policy.json).
role=$(mktemp); trap 'rm -f "$role"' EXIT
$A iam get-role-policy --role-name superci-pull --policy-name superci-pull --query PolicyDocument --output json > "$role" || { echo "refusing: the listener's role policy could not be read" >&2; exit 1; }
without_aws_env python3 -I -c '
import json, sys
want = {s["Sid"]: s for s in json.load(open(sys.argv[1]))["Statement"] if s["Sid"].startswith("Canary")}
have = {s.get("Sid"): s for s in json.load(open(sys.argv[2])).get("Statement", [])}
bad = sorted(sid for sid, s in want.items() if have.get(sid) != s)
sys.exit("refusing: the listener role lacks or differs in " + ", ".join(bad) + " (listener-policy.json); run pull/deploy/canary-iam.sh --dry-run, then canary-iam.sh" if bad else 0)
' "$here/listener-policy.json" "$role"
# A dispatch job a spot reclaim takes is kept on its machine's tags (rerun.go's TagLost: superci-pull-noticed-runner and
# superci-pull-noticed-job), so a restart re-runs it; a role that may not write them loses that with only a log line. IAM's
# simulator answers for the role's policy as it stands, before any upload.
lost_tags='[{"ContextKeyName":"aws:TagKeys","ContextKeyValues":["superci-pull-noticed","superci-pull-noticed-runner","superci-pull-noticed-job"],"ContextKeyType":"stringList"},{"ContextKeyName":"aws:ResourceTag/purpose","ContextKeyValues":["superci-pull"],"ContextKeyType":"string"}]'
tagging=$($A iam simulate-principal-policy --policy-source-arn "arn:aws:iam::$CI_RUNNERS_ACCOUNT:role/superci-pull" --action-names ec2:CreateTags \
  --resource-arns "arn:aws:ec2:us-east-1:$CI_RUNNERS_ACCOUNT:instance/i-00000000000000000" --context-entries "$lost_tags" \
  --query 'EvaluationResults[0].EvalDecision' --output text) || { echo "refusing: IAM's simulator could not answer for the listener role's ec2:CreateTags" >&2; exit 1; }
[ "$tagging" = allowed ] || {
  echo "refusing: the listener role may not tag a machine with a lost job's superci-pull-noticed-runner and superci-pull-noticed-job (ec2:CreateTags: $tagging), so a restart would forget the dispatch jobs a spot reclaim took; run pull/deploy/canary-iam.sh --dry-run --also TagAMachineIssuedOrNoticed, then canary-iam.sh --also TagAMachineIssuedOrNoticed" >&2
  exit 1
}
without_aws_env "$here/manifest.sh" "$DIR" listener > "$DIR/listener.RELEASE.json"
# The listener carries boot.sh and agent.py and picks the image at its start: a release whose machines would give a job
# another environment than Blacksmith's stops here, before anything is uploaded (parity.sh). PARITY_SKIP=<reason>
# releases without the check, for an emergency rollback; the reason goes into the release's bin/RELEASE.json as its
# "parity", which is "passed" otherwise. Docker is off the critical path (parity.sh): a failed docker check is printed and recorded as
# the release's "docker_parity" ("PASS", "FAIL (<checks>)" or "skipped: <reason>") and refuses nothing, unless PARITY_DOCKER_REQUIRED=1.
commit=$(without_aws_env python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["commit"])' "$DIR/REVISION")
dockerres=$(mktemp); trap 'rm -f "$role" "$dockerres"' EXIT
PARITY_RESULT=$dockerres "$here/parity.sh" "$commit" || { echo "refusing: the job environment differs from Blacksmith's (pull/deploy/parity.sh)" >&2; exit 1; }
# A machine that is lost must be replaceable: the commit's own pin is an image that exists, is ours and is available, and
# the identity hosts' templates and the listener's group name images that exist (templates.sh; no PARITY_SKIP skips it).
# They need not name the commit's pin, so a rollback to a commit with another pin passes. The dispatch templates are not
# checked here: the listener this release starts makes their next version on the commit's pin, and verify-release.sh checks
# them after the restart. TEMPLATES_SKIP=<reason> releases without the check, for an emergency; the reason goes into the
# release's bin/RELEASE.json as its "templates", which is "passed" otherwise.
if [ -n "${TEMPLATES_SKIP:-}" ]; then
  templates="skipped: $TEMPLATES_SKIP"
  echo "templates: SKIPPED for $commit by TEMPLATES_SKIP: $TEMPLATES_SKIP (no launch template checked before the upload)"
  echo "release: WARNING: the launch template check was skipped (TEMPLATES_SKIP: $TEMPLATES_SKIP); bin/RELEASE.json records it" >&2
else
  "$here/templates.sh" check --pre-upload --commit "$commit" || { echo "refusing: the commit's pin, or a launch template, names an image EC2 does not have, or one that is not ours or not available (pull/deploy/templates.sh; an emergency release needs TEMPLATES_SKIP=<reason>)" >&2; exit 1; }
  templates=passed
fi
if [ -n "${PARITY_SKIP:-}" ]; then
  parity="skipped: $PARITY_SKIP" dockerparity="skipped: $PARITY_SKIP"
  echo "release: WARNING: the parity check was skipped (PARITY_SKIP: $PARITY_SKIP); bin/RELEASE.json records it" >&2
else
  parity=passed dockerparity=$(cat "$dockerres")
  echo "release: docker parity: $dockerparity (docker gates only the jobs that use it; bin/RELEASE.json records it as docker_parity)"
fi
# The machine image's action archive list against the pins megpt-mono's workflows hold now: a warning, never a refusal (a pin the
# image lacks is downloaded as before, and a release must not wait on an image build); image.sh is where a drift fails.
without_aws_env "$here/actions-drift.sh" || true
without_aws_env python3 -I -c 'import json,sys; p=sys.argv[1]; r=json.load(open(p)); r["parity"]=sys.argv[2]; r["templates"]=sys.argv[3]; r["docker_parity"]=sys.argv[4]; open(p,"w").write(json.dumps(r, separators=(",", ":")) + "\n")' "$DIR/listener.RELEASE.json" "$parity" "$templates" "$dockerparity"
mv "$DIR/listener.RELEASE.json" "$T/bin/RELEASE.json"
want=$(release_json_sha "$T/bin/RELEASE.json" bin/superci-pull)
$SSH "cat > /tmp/superci-pull.check && chmod 755 /tmp/superci-pull.check" < "$T/bin/superci-pull"
$SSH "/tmp/superci-pull.check -validate -config /dev/stdin" < "$T/config/config.json" || { echo "refusing: config/config.json is invalid" >&2; exit 1; }
(cd "$T" && find . -type f ! -path ./bin/RELEASE.json | sed 's|^\./||' | LC_ALL=C sort) | while read -r k; do $A s3 cp --quiet "$T/$k" "$B/$k"; done
$A s3 cp --quiet "$T/bin/RELEASE.json" "$B/bin/RELEASE.json"
echo "released $(cat "$T/bin/RELEASE.json") to $B"
$SSH "set -e; sudo aws s3 cp --quiet $B/bin/superci-pull /usr/local/bin/superci-pull.new
[ \"\$(sha256sum < /usr/local/bin/superci-pull.new | cut -d' ' -f1)\" = $want ] || { echo 'refusing: the bucket binary is not the one RELEASE.json names'; exit 1; }
sudo install -m 755 /usr/local/bin/superci-pull.new /usr/local/bin/superci-pull && sudo /usr/local/bin/superci-pull-sync && sudo systemctl restart superci-pull && systemctl is-active superci-pull"
# A type that left a size leaves its hibernated pool's template in EC2 (the listener makes templates and never deletes one), and verify-release.sh
# fails on it as retired. The release that drops the type deletes it, here, after the restart and before verify: only a template of this commit's
# own sets whose type no set size launches now (templates.sh retire says which, and refuses anything else). A failed delete is a warning: the
# template stays, and verify-release.sh fails on it with the line to run by hand. A TEMPLATES_SKIP release deletes nothing.
if [ -n "${TEMPLATES_SKIP:-}" ]; then
  echo "retire: skipped (TEMPLATES_SKIP): no launch template is deleted"
else
  "$here/templates.sh" retire --commit "$commit" || echo "release: WARNING: a retired launch template could not be deleted (pull/deploy/templates.sh retire); verify-release.sh says which" >&2
fi
# The canary (canaryd.py on the listener's timers): installed from the bucket, each file at RELEASE.json's sha256 (canary-install.sh,
# itself checked here first). A release of a commit from before the canary installs none, and one already installed keeps running.
# The script lands in a file root makes (mktemp: a new name, root's, mode 600), never a fixed path in /tmp that another user could hold.
iwant=$(release_json_sha "$T/bin/RELEASE.json" deploy/canary-install.sh)
if [ -n "$iwant" ]; then
  $SSH "set -e; f=\$(sudo mktemp /tmp/canary-install.XXXXXXXX); trap 'sudo rm -f \"\$f\"' EXIT
sudo aws s3 cp --quiet $B/deploy/canary-install.sh \"\$f\"
[ \"\$(sudo sha256sum \"\$f\" | cut -d' ' -f1)\" = $iwant ] || { echo 'refusing: the bucket canary-install.sh is not the one RELEASE.json names'; exit 1; }
sudo bash \"\$f\" $LISTENER_BUCKET"
else
  echo "canary: release $commit has none to install"
fi
SSH=$SSH "$here/verify-release.sh" listener
