#!/bin/bash
# canary-iam.sh against the fake aws (testdata/aws): a live role policy without the Canary statements and a live listener template whose
# default version boots the listener-boot.sh of before the canary. Its dry run prints both diffs and writes nothing; it refuses any other
# change to the policy or the template; and it writes exactly one policy and one template version, made the default, that differs from
# the live default in UserData alone. Run by canary_iam_test.go; needs bash and python3.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export FAKE_AWS=$T/aws PATH=$here/testdata:$PATH
failed=0
check() { if [ "$1" = 0 ]; then echo "ok    $2"; else echo "FAIL  $2"; failed=1; fi; }
refuses() { local name=$1 want=$2; shift 2; out=$("$@" 2>&1); local rc=$?
  if [ $rc != 0 ] && grep -qF -- "$want" <<< "$out"; then check 0 "$name"; else check 1 "$name (rc $rc)"; echo "$out" | tail -8 | sed 's/^/      /'; fi; }
writes() { grep -cE 'iam put-role-policy|ec2 (create-launch-template-version|modify-launch-template|delete-launch-template-versions)' "$FAKE_AWS/calls.log"; }
calls() { grep -c -- "$1" "$FAKE_AWS/calls.log"; }

# The live world: the role's policy is listener-policy.json without its Canary statements, and the template's default (version 3, of 3)
# boots listener-boot.sh without its canary lines, filled with this listener's values.
world() { # [python statement over boot, the pre-canary listener-boot.sh text, and policy, the live policy]
  rm -rf "$FAKE_AWS"; mkdir -p "$FAKE_AWS"; : > "$FAKE_AWS/calls.log"
  python3 -I - "$here/listener-policy.json" "$here/listener-boot.sh" "$FAKE_AWS" "${1:-pass}" << 'PY'
import base64, json, os, sys
policy = json.load(open(sys.argv[1]))
policy["Statement"] = [s for s in policy["Statement"] if not s["Sid"].startswith("Canary")]
boot = "\n".join(l for l in open(sys.argv[2]).read().split("\n") if "canary" not in l.lower())
exec(sys.argv[4])
vals = {"@BUCKET@": "superci-pull-243891825325", "@EIP_ALLOC@": "eipalloc-0live", "@EIP@": "198.51.100.7", "@RUNNER_SGS@": "us-east-1=sg-0east1,us-east-2=sg-0east2"}
lines = []
for line in boot.split("\n"):
    for k, v in vals.items():
        line = line.replace(k, v, 1)
    lines.append(line)
data = {"ImageId": "ami-0livelistener", "InstanceType": "c7g.large", "IamInstanceProfile": {"Name": "superci-pull"}, "SecurityGroupIds": ["sg-0listener"],
        "UserData": base64.b64encode("\n".join(lines).encode()).decode(), "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
        "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}]}
old = dict(data, ImageId="ami-0older")
json.dump({"id": "lt-0listener", "default": 3, "versions": {"1": old, "2": old, "3": data}}, open(os.path.join(sys.argv[3], "listener-lt.json"), "w"))
json.dump(policy, open(os.path.join(sys.argv[3], "role-policy.json"), "w"))
PY
}
lt() { python3 -I -c "import json,sys; exec(sys.argv[2])" "$FAKE_AWS/listener-lt.json" "$1"; }
CI=$here/canary-iam.sh

world
out=$(bash "$CI" --dry-run 2>&1); rc=$?
[ $rc = 0 ] && grep -q '^  + CanaryAlarms: ' <<< "$out" && grep -q '^  + CanaryReads: ' <<< "$out" && grep -q '^  + CanaryState: ' <<< "$out" && grep -q '^  + CanaryLogsInsights: ' <<< "$out"
check $? "the dry run prints the policy's statement diff: the four Canary statements to add"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
grep -qF '+bash /tmp/superci-deploy/canary-install.sh "$BUCKET"' <<< "$out" && grep -qF 'values from the live user data: @BUCKET@=superci-pull-243891825325, @EIP_ALLOC@=eipalloc-0live, @EIP@=198.51.100.7, @RUNNER_SGS@=us-east-1=sg-0east1,us-east-2=sg-0east2' <<< "$out"
check $? "and the decoded user data's diff, with the values read from the live user data"
[ "$(writes)" = 0 ] && grep -q 'dry run: nothing written' <<< "$out"; check $? "and writes nothing"

world 'policy["Statement"] = [dict(s, Action=[a for a in s["Action"] if a != "ec2:DescribeVpcs"]) if s["Sid"] == "Read" else s for s in policy["Statement"]]'
refuses "it refuses when a statement that is not a Canary one differs (Read)" "outside the Canary statements, in Read" bash "$CI"
[ "$(writes)" = 0 ]; check $? "and writes nothing, the template neither"
refuses "and its dry run refuses the same" "outside the Canary statements, in Read" bash "$CI" --dry-run

world 'policy["Statement"] = [dict(s, Action=list(reversed(s["Action"]))) if isinstance(s["Action"], list) else dict(s, Action=[s["Action"]]) for s in policy["Statement"]]'
out=$(bash "$CI" --dry-run 2>&1); [ $? = 0 ] && ! grep -q '^  [~-] ' <<< "$out"; check $? "an action list in another order, or a string as a list of one, is not a difference"; grep -q '^  [~-] ' <<< "$out" && grep '^  [~-] ' <<< "$out" | head -3 | sed 's/^/      /'

world 'boot = boot.replace("dnf install -y -q amazon-cloudwatch-agent", "dnf install -y -q amazon-cloudwatch-agent-old")'
refuses "it refuses when a user data line that is not the canary's differs" "changed line(s) of the user data are not the canary's" bash "$CI"
[ "$(writes)" = 0 ]; check $? "and writes nothing, the policy neither"

world 'boot = boot.replace("BUCKET=@BUCKET@", "BUCKET=\"@BUCKET@\"")'
refuses "it refuses when the live user data's values cannot be read from listener-boot.sh's lines" "lines like listener-boot.sh's 'BUCKET=@BUCKET@'" bash "$CI"
[ "$(writes)" = 0 ]; check $? "and writes nothing"

world; touch "$FAKE_AWS/lt-drift"
refuses "it refuses when the version EC2 made differs from the default in more than UserData, and deletes it" "differs from the default it was made from in ImageId" bash "$CI"
[ "$(calls 'ec2 delete-launch-template-versions --region us-east-1 --launch-template-id lt-0listener --versions 4')" = 1 ] && [ "$(calls 'modify-launch-template')" = 0 ] && [ "$(calls 'put-role-policy')" = 0 ] &&
  lt 'd = json.load(open(sys.argv[1])); sys.exit(0 if d["default"] == 3 and sorted(d["versions"]) == ["1", "2", "3"] else 1)'
check $? "and the default stays version 3, and the policy is not put"

# CanaryAlarms is on "*": the canary lists alarms by prefix (describe-alarms --alarm-name-prefix), a request that names no alarm, and an
# alarm-level ARN would be denied there as a request against "*" is, which would leave every canary check a no-check.
python3 -I - "$here/listener-policy.json" << 'PY'
import json, sys
s = {x["Sid"]: x for x in json.load(open(sys.argv[1]))["Statement"]}["CanaryAlarms"]
assert s["Effect"] == "Allow" and s["Action"] == "cloudwatch:DescribeAlarms" and s["Resource"] == "*", s
PY
check $? "listener-policy.json's CanaryAlarms is cloudwatch:DescribeAlarms on \"*\" (a prefix listing names no alarm)"

# ready.py's reads on the listener (canaryd's ready timer), each as narrow as AWS allows:
#   CanaryReadyQuota        GetServiceQuota takes the quota's ARN: the on-demand standard vCPU quota (L-1216C47A) of the two regions ready.py judges, no other.
#   CanaryReadyLogGroups    DescribeLogGroups is a listing: costline asks it by --log-group-name-prefix, which IAM cannot read, and a listing names no group, so
#                           it is authorised against every log group of the account and region (log-group:*); a group's own ARN would deny it. us-east-1 only.
#   CanaryReadyListMetrics  ListMetrics has no resource type and no condition key (cloudwatch:namespace is PutMetricData's alone), so its one Resource is "*".
python3 -I - "$here/listener-policy.json" << 'PY'
import json, sys
st = {x["Sid"]: x for x in json.load(open(sys.argv[1]))["Statement"]}
want = {
    "CanaryReadyQuota": ("servicequotas:GetServiceQuota", ["arn:aws:servicequotas:us-east-1:243891825325:ec2/L-1216C47A", "arn:aws:servicequotas:us-east-2:243891825325:ec2/L-1216C47A"]),
    "CanaryReadyLogGroups": ("logs:DescribeLogGroups", "arn:aws:logs:us-east-1:243891825325:log-group:*"),
    "CanaryReadyListMetrics": ("cloudwatch:ListMetrics", "*"),
}
for sid, (action, resource) in want.items():
    s = st.get(sid)
    assert s is not None, f"no {sid} statement: {sorted(x for x in st if x.startswith('CanaryReady'))}"
    assert (s["Effect"], s["Action"], s["Resource"], s.get("Condition")) == ("Allow", action, resource, None), s
assert "CanaryReadyReads" not in st
assert not [s["Sid"] for s in st.values() if s["Sid"].startswith("CanaryReady") and s["Sid"] not in want], "a new CanaryReady statement is pinned here, with why"
PY
check $? "listener-policy.json's CanaryReady statements: the two quotas by ARN, the log groups of us-east-1, and ListMetrics on \"*\" (it has no resource type)"

# --also <Sid>: besides Canary*, a statement named on the command line may differ (the live role without MetricsRead, which up.sh was not rerun for).
NOMR='policy["Statement"] = [s for s in policy["Statement"] if s["Sid"] != "MetricsRead"]'
world "$NOMR"
refuses "without --also, a missing MetricsRead refuses" "outside the Canary statements, in MetricsRead" bash "$CI" --dry-run
world "$NOMR"
out=$(bash "$CI" --also MetricsRead --dry-run 2>&1); rc=$?
[ $rc = 0 ] && grep -q '^  + MetricsRead \[--also\]: ' <<< "$out" && grep -q '^  + CanaryAlarms: ' <<< "$out" && ! grep -q '^  + MetricsRead: ' <<< "$out" && [ "$(writes)" = 0 ]
check $? "--also MetricsRead lets the missing MetricsRead through, printed and marked, and the dry run writes nothing"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
world 'policy["Statement"] = [dict(s, Action="cloudwatch:GetMetricStatistics") if s["Sid"] == "MetricsRead" else s for s in policy["Statement"]]'
out=$(bash "$CI" --also MetricsRead --dry-run 2>&1); rc=$?
[ $rc = 0 ] && grep -q '^  ~ MetricsRead \[--also\]:' <<< "$out" && grep -q 'live .*GetMetricStatistics' <<< "$out" && grep -q 'file .*GetMetricData' <<< "$out"
check $? "a MetricsRead that differs is printed live against file, marked"
world "$NOMR"
out=$(bash "$CI" --also MetricsRead 2>&1); rc=$?
[ $rc = 0 ] && [ "$(writes)" = 3 ] && cmp -s <(python3 -I -m json.tool --sort-keys "$FAKE_AWS/role-policy.json") <(python3 -I -m json.tool --sort-keys "$here/listener-policy.json")
check $? "a real run with --also MetricsRead puts the whole policy and the template"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'

world "$NOMR"$'\n''policy["Statement"] = [dict(s, Action=[a for a in s["Action"] if a != "ec2:DescribeVpcs"]) if s["Sid"] == "Read" else s for s in policy["Statement"]]'
refuses "a differing Sid not named (Read) still refuses beside --also MetricsRead" "outside the Canary statements, in Read" bash "$CI" --also MetricsRead
[ "$(writes)" = 0 ]; check $? "and writes nothing"
out=$(bash "$CI" --also MetricsRead --dry-run 2>&1); grep -q '^  + MetricsRead \[--also\]: ' <<< "$out" && grep -qF 'outside the Canary statements, in Read (--also: MetricsRead)' <<< "$out"
check $? "and the refusal lists Read as the difference, with MetricsRead only as the named exception"

world
out=$(bash "$CI" --also MetricsRead --also NoSuchSid --dry-run 2>&1); rc=$?
[ $rc = 0 ] && grep -qF '(--also MetricsRead: no difference, nothing to allow)' <<< "$out" && grep -qF '(--also NoSuchSid: no difference, nothing to allow)' <<< "$out"
check $? "--also naming a Sid that does not differ is harmless and reported"
world 'policy["Version"] = "2008-10-17"'
refuses "a differing policy Version refuses even beside --also" "Version (2008-10-17 live" bash "$CI" --also Version --dry-run

for bad in "--also" "--also=MetricsRead" "--bogus" "MetricsRead"; do
  world; refuses "usage on '$bad'" "usage:" bash "$CI" $bad
done
[ "$(grep -vc 'sts get-caller-identity' "$FAKE_AWS/calls.log")" = 0 ]; check $? "and a usage error calls nothing"

# A dry run shows both diffs even when one part refuses, and writes nothing; a real run with either part refused writes nothing.
world 'policy["Statement"] = [dict(s, Action=[a for a in s["Action"] if a != "ec2:DescribeVpcs"]) if s["Sid"] == "Read" else s for s in policy["Statement"]]'
out=$(bash "$CI" --dry-run 2>&1); rc=$?
[ $rc != 0 ] && grep -qF 'outside the Canary statements, in Read' <<< "$out" && grep -qF '+bash /tmp/superci-deploy/canary-install.sh "$BUCKET"' <<< "$out" && [ "$(writes)" = 0 ]
check $? "the dry run of a refused policy still prints the launch template diff, refuses, and writes nothing"
world 'boot = boot.replace("dnf install -y -q amazon-cloudwatch-agent", "dnf install -y -q amazon-cloudwatch-agent-old")'
out=$(bash "$CI" --dry-run 2>&1); rc=$?
[ $rc != 0 ] && grep -qF "changed line(s) of the user data are not the canary's" <<< "$out" && grep -q '^  + CanaryAlarms: ' <<< "$out" && [ "$(writes)" = 0 ]
check $? "the dry run of a refused template still prints the policy diff, refuses, and writes nothing"
world 'policy["Statement"] = [dict(s, Action=[a for a in s["Action"] if a != "ec2:DescribeVpcs"]) if s["Sid"] == "Read" else s for s in policy["Statement"]]'$'\n''boot = boot.replace("dnf install -y -q amazon-cloudwatch-agent", "dnf install -y -q amazon-cloudwatch-agent-old")'
out=$(bash "$CI" --dry-run 2>&1); rc=$?
[ $rc != 0 ] && grep -qF 'outside the Canary statements, in Read' <<< "$out" && grep -qF "changed line(s) of the user data are not the canary's" <<< "$out" && [ "$(writes)" = 0 ]
check $? "with both parts refused the dry run prints both refusals"
out=$(bash "$CI" 2>&1); rc=$?
[ $rc != 0 ] && grep -qF 'outside the Canary statements, in Read' <<< "$out" && grep -qF "changed line(s) of the user data are not the canary's" <<< "$out" && [ "$(writes)" = 0 ]
check $? "a real run with both parts refused prints both and writes nothing"
world "$NOMR"$'\n''boot = boot.replace("dnf install -y -q amazon-cloudwatch-agent", "dnf install -y -q amazon-cloudwatch-agent-old")'
out=$(bash "$CI" --also MetricsRead 2>&1); rc=$?
[ $rc != 0 ] && grep -q '^  + MetricsRead \[--also\]: ' <<< "$out" && [ "$(writes)" = 0 ]
check $? "a real run whose policy passes (--also) but whose template refuses writes nothing, the policy neither"

world; echo 111111111111 > "$FAKE_AWS/account"
refuses "it refuses credentials of another account" "account 111111111111 is not ci-runners" bash "$CI" --dry-run
[ "$(grep -vc 'sts get-caller-identity' "$FAKE_AWS/calls.log")" = 0 ]; check $? "and calls nothing else"

world
cp "$FAKE_AWS/listener-lt.json" "$T/before.json"
out=$(bash "$CI" 2>&1); rc=$?
check $rc "it puts the policy and the template"; [ $rc = 0 ] || echo "$out" | tail -8 | sed 's/^/      /'
[ "$(calls 'iam put-role-policy --role-name superci-pull --policy-name superci-pull --policy-document file://')" = 1 ] && [ "$(calls 'ec2 create-launch-template-version')" = 1 ] &&
  [ "$(calls 'ec2 modify-launch-template --region us-east-1 --launch-template-id lt-0listener --default-version 4')" = 1 ] && [ "$(writes)" = 3 ]
check $? "with exactly one put-role-policy, one create-launch-template-version and one modify-launch-template"
grep -q 'create-launch-template-version .*--source-version 3 ' "$FAKE_AWS/calls.log"; check $? "and the version is made from the live default (--source-version 3)"
cmp -s <(python3 -I -m json.tool --sort-keys "$FAKE_AWS/role-policy.json") <(python3 -I -m json.tool --sort-keys "$here/listener-policy.json"); check $? "the role's policy is listener-policy.json"
python3 -I - "$T/before.json" "$FAKE_AWS/listener-lt.json" "$here/listener-boot.sh" << 'PY'
import base64, json, sys
b, a = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
old, new = b["versions"]["3"], a["versions"]["4"]
assert a["default"] == 4, a["default"]
assert {k: v for k, v in new.items() if k != "UserData"} == {k: v for k, v in old.items() if k != "UserData"}, "a field other than UserData changed"
want = open(sys.argv[3]).read().replace("@BUCKET@", "superci-pull-243891825325").replace("@EIP_ALLOC@", "eipalloc-0live").replace("@EIP@", "198.51.100.7").replace("@RUNNER_SGS@", "us-east-1=sg-0east1,us-east-2=sg-0east2")
assert base64.b64decode(new["UserData"]).decode() == want, "the user data is not listener-boot.sh with the live values"
PY
check $? "version 4 is the default, the same as version 3 but for its UserData, which is listener-boot.sh with the live values (the AMI too)"
: > "$FAKE_AWS/calls.log"
out=$(bash "$CI" 2>&1); [ $? = 0 ] && [ "$(writes)" = 0 ] && grep -q 'nothing to do' <<< "$out"; check $? "and run again it writes nothing"
exit $failed
