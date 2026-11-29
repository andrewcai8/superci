#!/bin/bash
# Puts in place what the listener canary needs from AWS, and nothing else. It stands in for up.sh, which would also move the listener's
# launch template to the newest AMI and run its security group, address, bucket and parameter steps again.
#
#   (a) The listener role's inline policy (superci-pull/superci-pull) becomes listener-policy.json. Both are normalised (an action or
#       resource list's order and a one-item list against its string do not count) and compared statement by statement, by Sid. It
#       refuses, writing nothing, when any statement whose Sid does not start with Canary differs, except a statement whose Sid is named
#       with --also <Sid> (repeatable): that one may differ too, and is printed marked [--also]. A Sid named with --also that does not
#       differ is reported and changes nothing. The policy's Version is never let through.
#   (b) The listener's launch template (superci-pull-listener) gets a version made from its live default version (--source-version: EC2
#       copies that version's data) with only UserData given: listener-boot.sh filled in as up.sh fills it, with @BUCKET@, @EIP_ALLOC@,
#       @EIP@ and @RUNNER_SGS@ taken from the live user data's own lines, not looked up again. It refuses, writing nothing, unless every
#       line of the user data that changes names the canary. The new version is read back: when anything but UserData differs from the
#       default it was made from, it is deleted and the default stays. Otherwise it becomes the default. The AMI never changes here.
#
# Both checks always run, and both diffs are printed, before any write: when one part refuses, the other's diff is still shown, and the
# script exits 1 with nothing written, with or without --dry-run. --dry-run prints both diffs and writes nothing. Run it with the
# ci-runners credentials exported (for example: eval "$(aws configure export-credentials --profile ci-runners --format env)"): it
# refuses any other account.
#
#   pull/deploy/canary-iam.sh [--also <Sid>]... --dry-run
#   pull/deploy/canary-iam.sh [--also <Sid>]...
set -euo pipefail
DRY=0
ALSO=()
usage() { echo "usage: $0 [--also <Sid>]... [--dry-run]" >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --also) [ $# -ge 2 ] && [ -n "$2" ] && [ "${2#--}" = "$2" ] || usage; ALSO+=("$2"); shift 2 ;;
    *) usage ;;
  esac
done
A=aws
R=us-east-1
ROLE=superci-pull
LT_NAME=superci-pull-listener
here=$(cd "$(dirname "$0")" && pwd)
account=$($A sts get-caller-identity --query Account --output text)
[ "$account" = 243891825325 ] || { echo "refusing: the exported credentials are account ${account:-none}, not ci-runners (243891825325)" >&2; exit 1; }
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

PY=$(cat << 'PY'
import base64, difflib, json, re, sys, urllib.parse

def norm(v):
    """A policy value as IAM means it: keys sorted, a list of strings a sorted set, one string the same as a list of one."""
    if isinstance(v, dict):
        return {k: norm(x) for k, x in sorted(v.items())}
    if isinstance(v, list):
        items = [norm(x) for x in v]
        if items and all(isinstance(x, str) for x in items):
            items = sorted(set(items))
            return items[0] if len(items) == 1 else items
        return items
    return v

def doc(path):
    d = json.load(open(path))
    if isinstance(d, str):  # an API that hands back the URL-encoded text
        d = json.loads(urllib.parse.unquote(d))
    return d

def statements(d):
    out = {}
    for s in d.get("Statement", []):
        s = norm(s)
        out[s.get("Sid") or "(no Sid) " + json.dumps(s, sort_keys=True)] = s
    return out

def policy(live, want, *also):
    """Prints the statement-level diff of the live policy against the file; exit 3 when a statement differs that is neither a Canary one nor
    named in `also`, 4 when none differs. A differing statement named in `also` is marked [--also]."""
    lv, wv = doc(live), doc(want)
    l, w = statements(lv), statements(wv)
    changed = []
    for sid in sorted(set(l) | set(w)):
        if l.get(sid) == w.get(sid):
            continue
        changed.append(sid)
        tag = " [--also]" if sid in also and not sid.startswith("Canary") else ""
        if sid not in l:
            print(f"  + {sid}{tag}: {json.dumps(w[sid], sort_keys=True)}")
        elif sid not in w:
            print(f"  - {sid}{tag}: {json.dumps(l[sid], sort_keys=True)}")
        else:
            print(f"  ~ {sid}{tag}:\n      live {json.dumps(l[sid], sort_keys=True)}\n      file {json.dumps(w[sid], sort_keys=True)}")
    for a in sorted(set(also) - set(changed)):
        print(f"  (--also {a}: no difference, nothing to allow)")
    other = [s for s in changed if not s.startswith("Canary") and s not in also]
    if lv.get("Version") != wv.get("Version"):
        other.append(f"Version ({lv.get('Version')} live, {wv.get('Version')} in the file)")
    if other:
        print("refusing: the live policy differs from listener-policy.json outside the Canary statements, in " + ", ".join(other)
              + (" (--also: " + ", ".join(sorted(also)) + ")" if also else "")
              + ": that is up.sh's change to make, not this one's", file=sys.stderr)
        sys.exit(3)
    if not changed:
        print("  (none: the live policy is listener-policy.json)")
        sys.exit(4)

PH = ("@BUCKET@", "@EIP_ALLOC@", "@EIP@", "@RUNNER_SGS@")  # in up.sh's sed order: s|@BUCKET@|..|; s|@EIP_ALLOC@|..|; s|@EIP@|..|; s|@RUNNER_SGS@|..|

def render(text, values):
    """listener-boot.sh as up.sh's sed fills it: each placeholder's first match on a line, in PH's order."""
    out = []
    for line in text.split("\n"):
        for ph in PH:
            line = line.replace(ph, values[ph], 1)
        out.append(line)
    return "\n".join(out)

def values_of(template, live):
    """The placeholders' values the live user data was filled with, read from its lines that match the template's placeholder lines."""
    found = {}
    for t in template.split("\n"):
        if not any(ph in t for ph in PH):
            continue
        pat, seen = re.escape(t), set()
        for ph in PH:
            while re.escape(ph) in pat:
                group = ph.strip("@")
                pat = pat.replace(re.escape(ph), f"(?P={group})" if group in seen else f"(?P<{group}>[A-Za-z0-9.,=_-]+)", 1)
                seen.add(group)
        hits = [m for m in (re.fullmatch(pat, line) for line in live.split("\n")) if m]
        if len(hits) != 1:
            sys.exit(f"refusing: the live user data has {len(hits)} lines like listener-boot.sh's {t.strip()[:120]!r} (one wanted): its values cannot be read")
        for g, v in hits[0].groupdict().items():
            if found.setdefault("@" + g + "@", v) != v:
                sys.exit(f"refusing: the live user data gives @{g}@ two values, {found['@' + g + '@']} and {v}")
    missing = [ph for ph in PH if ph not in found]
    if missing:
        sys.exit(f"refusing: listener-boot.sh has no line for {missing}")
    return found

def userdata(versions, boot, out_b64):
    """Prints the decoded user data's diff, live default against listener-boot.sh filled with the live values, and writes the new UserData
    (base64) to out_b64; exit 3 when a changed line does not name the canary, 4 when nothing changes."""
    v = json.load(open(versions))["LaunchTemplateVersions"][0]
    live = base64.b64decode(v["LaunchTemplateData"].get("UserData", "")).decode()
    template = open(boot).read()
    values = values_of(template, live)
    new = render(template, values)
    print("  values from the live user data: " + ", ".join(f"{k}={values[k]}" for k in PH))
    diff = list(difflib.unified_diff(live.split("\n"), new.split("\n"), f"version {v['VersionNumber']} (live default)", "listener-boot.sh", lineterm="", n=1))
    for line in diff:
        print("  " + line)
    changed = [l[1:] for l in diff if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    other = [l for l in changed if "canary" not in l.lower()]
    if other:
        print(f"refusing: {len(other)} changed line(s) of the user data are not the canary's, the first: {other[0][:160]!r}: that is up.sh's change to make", file=sys.stderr)
        sys.exit(3)
    open(out_b64, "w").write(base64.b64encode(new.encode()).decode())
    if not changed:
        print("  (none: the live default's user data is listener-boot.sh)")
        sys.exit(4)

def same(before, after, b64):
    """exit 0 when the version `after` is `before` with UserData = b64 and nothing else changed; else prints what differs, exit 3."""
    b = json.load(open(before))["LaunchTemplateVersions"][0]["LaunchTemplateData"]
    a = json.load(open(after))["LaunchTemplateVersions"][0]["LaunchTemplateData"]
    want = dict(b, UserData=open(b64).read())
    bad = sorted(k for k in set(a) | set(want) if a.get(k) != want.get(k))
    if bad:
        print("refusing: the new version differs from the default it was made from in " + ", ".join(bad) + " (only UserData may)", file=sys.stderr)
        sys.exit(3)

{"policy": policy, "userdata": userdata, "same": same}[sys.argv[1]](*sys.argv[2:])
PY
)
py() { python3 -I -c "$PY" "$@"; }

echo "policy: role $ROLE, policy $ROLE, live against $here/listener-policy.json"
$A iam get-role-policy --role-name $ROLE --policy-name $ROLE --query PolicyDocument --output json > "$tmp/live-policy.json"
rc=0; py policy "$tmp/live-policy.json" "$here/listener-policy.json" ${ALSO[@]+"${ALSO[@]}"} || rc=$?
refused=0
case $rc in 0) put_policy=1 ;; 4) put_policy=0 ;; *) put_policy=0; refused=1 ;; esac

echo "launch template: $LT_NAME, its default version's user data against $here/listener-boot.sh"
lt=$($A ec2 describe-launch-templates --region $R --launch-template-names $LT_NAME --query 'LaunchTemplates[0].LaunchTemplateId' --output text)
[ -n "$lt" ] && [ "$lt" != None ] || { echo "refusing: no launch template $LT_NAME" >&2; exit 1; }
$A ec2 describe-launch-template-versions --region $R --launch-template-id "$lt" --versions '$Default' --output json > "$tmp/default.json"
src=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["LaunchTemplateVersions"][0]["VersionNumber"])' "$tmp/default.json")
rc=0; py userdata "$tmp/default.json" "$here/listener-boot.sh" "$tmp/userdata.b64" || rc=$?
case $rc in 0) put_template=1 ;; 4) put_template=0 ;; *) put_template=0; refused=1 ;; esac

if [ $refused = 1 ]; then
  echo "refused: nothing written$([ "$DRY" = 1 ] && echo " (dry run)")" >&2
  exit 1
fi

if [ "$DRY" = 1 ]; then
  echo "dry run: nothing written; without --dry-run this would $([ $put_policy = 1 ] && echo "put the policy" || echo "leave the policy") and $([ $put_template = 1 ] && echo "make a version of $lt from version $src with the user data above, as its default" || echo "leave the template")"
  exit 0
fi
if [ $put_template = 1 ]; then
  v=$($A ec2 create-launch-template-version --region $R --launch-template-id "$lt" --source-version "$src" \
    --version-description "canary-iam.sh: version $src with the canary's listener-boot.sh" \
    --launch-template-data "{\"UserData\":\"$(cat "$tmp/userdata.b64")\"}" --query LaunchTemplateVersion.VersionNumber --output text)
  $A ec2 describe-launch-template-versions --region $R --launch-template-id "$lt" --versions "$v" --output json > "$tmp/new.json"
  if ! py same "$tmp/default.json" "$tmp/new.json" "$tmp/userdata.b64"; then
    $A ec2 delete-launch-template-versions --region $R --launch-template-id "$lt" --versions "$v" > /dev/null || echo "and version $v could not be deleted: aws ec2 delete-launch-template-versions --region $R --launch-template-id $lt --versions $v" >&2
    echo "version $v deleted; the default stays $src, and nothing else was written" >&2
    exit 1
  fi
fi
if [ $put_policy = 1 ]; then
  $A iam put-role-policy --role-name $ROLE --policy-name $ROLE --policy-document "file://$here/listener-policy.json"
  echo "policy: put"
fi
if [ $put_template = 1 ]; then
  $A ec2 modify-launch-template --region $R --launch-template-id "$lt" --default-version "$v" > /dev/null
  echo "launch template: $lt version $v (from $src, user data only) is the default; it reaches the listener when its instance is next replaced"
fi
[ $put_policy = 1 ] || [ $put_template = 1 ] || echo "nothing to do: the policy and the launch template are already in place"
