#!/bin/bash
# Checks, reading only, that every launch template of superci-pull names an image that exists, so a machine that is
# lost can be replaced (Nov 28: both identity hosts' templates named a RunsOn image RunsOn had deregistered, and
# run-instances answered InvalidAMIID.NotFound). For each region of config.json, every template tagged
# purpose=superci-pull or named superci-pull-*:
#   (every region)               config.json's pin for the region exists, is ours and is available: the machines a release boots
#   superci-pull-identity-<az>   $Default's image exists, is ours and is available. It need not be the pin: an identity host is a
#                                machine as it was made, and a rollback releases a commit whose pin is another copy (a note says so)
#   <deployment>-<size>          (the config's deployment, superci-pull; each size of config.json) $Default and $Latest, the version the listener launches, name
#                                the commit's pin (the listener makes $Latest the default: fleet.go ensureTemplate); after the restart of a release
#   <deployment>-<size>-hib-<type>  (a size of the merged config, config.json under deploy/override.json, with dispatch true and
#                                hibernated above 0, and a type of that size: the hibernated pool's templates, hib.go ensureHibTemplates)
#                                $Default and $Latest name the commit's pin as a dispatch template's do, and each is what makes it a
#                                hibernated pool's: HibernationOptions.Configured true and an encrypted root. A hib template of a type
#                                that left the size is retired.
#   <deployment>-<size>-hib-<type>  (a size whose hibernated is 0, or that is not a dispatch size, but whose types still hold <type>) is
#                                kept, a note: no pool runs now, and `retire` refuses to delete it (the size still launches the type), so
#                                the listener's next turn-on of the pool reuses it. Its versions are not read.
#   superci-pull-listener        the version its Auto Scaling group launches names an image that exists and is available
#                                (Amazon's AL2023, not the pin); its DeprecationTime is printed as a note
#   another deployment's         (tagged superci-pull-deployment=<other>: a dev listener's) is noted, not checked
#   any other                    is retired: fails, with the delete-launch-template line to run by hand. `check` never deletes it;
#                                `retire` (below) deletes the hibernated pool's of a type that left its size. `check` fails only what
#                                `retire` would delete or is not its to judge, never a template `retire` keeps for its size's type.
# Prints a line per check and exits 1 when any fails.
#
#   pull/deploy/templates.sh check [--pre-upload] [--commit <rev>]
#   pull/deploy/templates.sh retire [--dry-run] [--commit <rev>]
#
# retire deletes the launch templates `check` calls retired, and only the ones that are the release's own to retire, judged by the
# released commit's config alone: it refuses before any EC2 call (exit 1, one line) with no --commit, a commit whose pull/config.json
# cannot be read, or one from before the pin, and never falls back to this checkout's config as `check` does. A
# type that left a size leaves its hibernated template behind (the listener makes templates and never deletes one; the release that
# drops a type is the one that must clean up, or verify-release.sh fails on it for ever). release.sh runs it after the listener's
# restart and before verify-release.sh. For each retired template it reads its id and name again, and deletes it only when all hold:
#   - the name starts with superci-pull- (a template of another name, found by its purpose tag alone, is refused);
#   - the name is <deployment>-<size>-hib-<type> of a size of the release's own config (config.json under override.json);
#   - <type> is not one that size launches now: a template of a type the set still uses, hibernated or running, is refused, so a size
#     whose pool is turned off keeps its templates (the listener's next turn-on reuses them) and a dispatch template, another size's
#     template, an identity host's and the listener's are never candidates.
# Each delete and each refusal is a line (`deleted`, `refused`); --dry-run prints `would delete` and deletes nothing. Exit 1 when a
# delete fails (the template stays, and verify-release.sh then fails on it with its by-hand line), else 0: a refusal is the template
# left for a person, and verify-release.sh says so.
#
# --pre-upload checks the commit's pin and the identity and listener templates only: a dispatch template names the pin once
# the listener this release starts has made its next version, and a hibernated pool's templates are the listener's to make
# after its restart (a commit that turns the pool on has none yet), so checking them before the upload would block the release
# that fixes them (release.sh; verify-release.sh checks all after the restart, with the commit it released). A rollback
# passes: it refuses only when the released commit's own pin is not usable or another template's image is not, and the
# identity and listener templates need not name the commit's pin (release.sh's TEMPLATES_SKIP=<reason> skips the
# pre-upload check for an emergency, and RELEASE.json records why).
# --commit reads the pin and the sizes from the commit's pull/config.json and pull/deploy/override.json, as parity.sh does. A commit from before the pin
# (no "image" in its config.json) has none: its dispatch templates need only an image that exists and is available, and the
# regions and sizes are this checkout's. A commit whose config.json cannot be read is checked by this checkout's config (a note says so).
set -uo pipefail
USAGE="usage: templates.sh check [--pre-upload] [--commit <rev>] | retire [--dry-run] [--commit <rev>]"
ACT=${1:-}
case "$ACT" in check | retire) ;; *) echo "$USAGE" >&2; exit 2 ;; esac
shift
SCOPE=all REV= DRY=
while [ $# -gt 0 ]; do
  case "$1" in
    --pre-upload) [ "$ACT" = check ] || { echo "$USAGE" >&2; exit 2; }; SCOPE=pre ;;
    --dry-run) [ "$ACT" = retire ] || { echo "$USAGE" >&2; exit 2; }; DRY=1 ;;
    --commit) REV=${2:?commit}; shift ;;
    *) echo "$USAGE" >&2; exit 2 ;;
  esac
  shift
done
A="aws --profile ci-runners"
OUR=243891825325
[ "$($A sts get-caller-identity --query Account --output text)" = $OUR ] || { echo "refusing: not ci-runners" >&2; exit 1; }
here=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
cp "$here/config.json" "$tmp/config.json"
cp "$here/deploy/override.json" "$tmp/override.json" 2> /dev/null || echo '{}' > "$tmp/override.json"
MODE=pin
# retire judges by the released commit's own config and no other: WHY says why it could not be read from $REV, and a retire with one deletes nothing.
WHY=
[ -n "$REV" ] || WHY="no --commit: retire deletes only by the released commit's own config.json and override.json, never this checkout's"
if [ -n "$REV" ]; then
  if git -C "$here/.." show "$REV:pull/config.json" > "$tmp/rev-config.json" 2> /dev/null && python3 -I -c 'import json,sys; json.load(open(sys.argv[1]))' "$tmp/rev-config.json" 2> /dev/null; then
    if python3 -I -c 'import json,sys; sys.exit(0 if "image" in json.load(open(sys.argv[1])) else 1)' "$tmp/rev-config.json"; then
      cp "$tmp/rev-config.json" "$tmp/config.json"
      # The override the commit's listener runs over it (a commit with none has none).
      git -C "$here/.." show "$REV:pull/deploy/override.json" > "$tmp/override.json" 2> /dev/null || echo '{}' > "$tmp/override.json"
    else
      MODE=nopin
      WHY="$REV is from before the pin (no image in its pull/config.json): its sets are not read from this checkout"
    fi
  else
    echo "note  $REV has no readable pull/config.json: its pin is read from this checkout's config.json" >&2
    WHY="$REV has no readable pull/config.json: retire will not judge by this checkout's"
  fi
fi
if [ "$ACT" = retire ] && [ -n "$WHY" ]; then
  echo "refusing: retire deletes nothing: $WHY" >&2
  exit 1
fi
exec python3 -I - "$tmp/config.json" "$SCOPE" "$OUR" "$MODE" "$tmp/override.json" "$ACT" "$DRY" << 'PY'
import json, re, subprocess, sys

config, scope, our, mode = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3], sys.argv[4]
action, dry = sys.argv[6], bool(sys.argv[7])
try:
    override = json.load(open(sys.argv[5]))
except ValueError:
    override = {}
A = ["aws", "--profile", "ci-runners"]
bad = 0
gone = refused = 0


def ok(msg):
    print("ok    " + msg)


def note(msg):
    print("note  " + msg)


def fail(msg):
    global bad
    bad = 1
    print("FAIL  " + msg)


def aws(*args):
    """The call's JSON, or None when it fails (the CLI's own message goes to stderr, so a failed call is not silent)."""
    p = subprocess.run(A + list(args) + ["--output", "json"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
    if p.returncode != 0:
        return None
    return json.loads(p.stdout) if p.stdout.strip() else {}


images = {}


def image(region, ami):
    """(owner, state, deprecation time) of an image, or None when EC2 does not list it."""
    if (region, ami) not in images:
        r = aws("ec2", "describe-images", "--region", region, "--image-ids", ami) if re.fullmatch(r"ami-[0-9a-f]{8}([0-9a-f]{9})?", ami or "") else None
        i = (r or {}).get("Images") or []
        images[(region, ami)] = (i[0].get("OwnerId"), i[0].get("State"), i[0].get("DeprecationTime")) if i else None
    return images[(region, ami)]


def version_data(region, t, numbers):
    """{version number: LaunchTemplateData} of a template's versions."""
    r = aws("ec2", "describe-launch-template-versions", "--region", region, "--launch-template-id", t["LaunchTemplateId"],
            "--versions", *sorted({str(n) for n in numbers}))
    if r is None:
        return None
    return {v["VersionNumber"]: v.get("LaunchTemplateData") or {} for v in r.get("LaunchTemplateVersions", [])}


def versions(region, t, numbers):
    """{version number: image id} of a template's versions."""
    d = version_data(region, t, numbers)
    return None if d is None else {n: x.get("ImageId") for n, x in d.items()}


def tag(t, key):
    return next((x["Value"] for x in t.get("Tags", []) if x["Key"] == key), None)


def usable(region, where, subject, ami, ours):
    """The image exists, is available and, when it must be, ours: prints the check and returns whether it passed."""
    img = image(region, ami)
    if img is None:
        fail("%s: %s does not exist (EC2 does not list it)" % (where, subject))
    elif ours and img[0] != our:
        fail("%s: %s is owned by %s, not %s" % (where, subject, img[0], our))
    elif img[1] != "available":
        fail("%s: %s is %s, not available" % (where, subject, img[1]))
    else:
        ok("%s: %s" % (where, subject))
        return True
    return False


def commit_pin(region, pin):
    """The machines a release boots: the commit's pin for the region exists, is ours and is available."""
    if mode == "nopin":
        note("%s: the commit names no image pin (it is from before the pin): its pin is not checked" % region)
    elif not pin:
        fail("%s: the commit's config.json pins no image for %s" % (region, region))
    else:
        usable(region, region, "the commit's pin %s" % pin, pin, True)


def pinned(region, name, v, which, ami, pin):
    """One dispatch version that must name the commit's pin: it does, and the pin is usable (ours too, except with no pin)."""
    where = "%s %s v%s (%s)" % (region, name, v, which)
    if mode == "pin" and ami != pin:
        fail("%s: names %s, not %s, config.json's pin for %s" % (where, ami, pin, region))
        return
    usable(region, where, "image %s" % ami, ami, mode == "pin")


def identity(region, name, v, ami, pin):
    """An identity template's $Default: an image that exists, is ours and is available, not necessarily the commit's pin."""
    where = "%s %s v%s ($Default)" % (region, name, v)
    if usable(region, where, "image %s" % ami, ami, True) and mode == "pin" and ami != pin:
        note("%s: image %s is not the commit's pin %s (the host was made before this release, as after a rollback)" % (where, ami, pin))


def hib(region, name, v, which, data):
    """What makes a template a hibernated pool's: its machines are launched able to hibernate, on an encrypted root."""
    where = "%s %s v%s (%s)" % (region, name, v, which)
    good = True
    if (data.get("HibernationOptions") or {}).get("Configured") is not True:
        fail("%s: HibernationOptions.Configured is not true: the machines it launches cannot hibernate" % where)
        good = False
    ebs = [m["Ebs"] for m in data.get("BlockDeviceMappings") or [] if m.get("Ebs")]
    if not ebs or not all(e.get("Encrypted") is True for e in ebs):
        fail("%s: its root is not encrypted: a hibernated machine's memory is written there" % where)
        good = False
    if good:
        ok("%s: hibernation configured, root encrypted" % where)


def listener(region, t):
    g = aws("autoscaling", "describe-auto-scaling-groups", "--region", region, "--auto-scaling-group-names", "superci-pull-listener")
    groups = (g or {}).get("AutoScalingGroups") or []
    if g is None:
        fail("%s superci-pull-listener: its Auto Scaling group could not be read" % region)
        return
    if not groups:
        note("%s superci-pull-listener: no Auto Scaling group yet (deploy/up.sh makes it once a release is in place)" % region)
        return
    lt = groups[0].get("LaunchTemplate") or (groups[0].get("MixedInstancesPolicy") or {}).get("LaunchTemplate", {}).get("LaunchTemplateSpecification") or {}
    if lt.get("LaunchTemplateId") != t["LaunchTemplateId"]:
        fail("%s superci-pull-listener: its group launches template %s, not %s" % (region, lt.get("LaunchTemplateId"), t["LaunchTemplateId"]))
        return
    want = lt.get("Version", "$Default")
    n = {"$Default": t["DefaultVersionNumber"], "$Latest": t["LatestVersionNumber"]}.get(want)
    if n is None:
        n = int(want)
    where = "%s superci-pull-listener v%s (its group's %s)" % (region, n, want)
    vs = versions(region, t, [n])
    if vs is None or n not in vs:
        fail("%s: the version could not be read" % where)
        return
    ami = vs[n]
    img = image(region, ami)
    if img is None:
        fail("%s: image %s does not exist (EC2 does not list it)" % (where, ami))
    elif img[1] != "available":
        fail("%s: image %s is %s, not available" % (where, ami, img[1]))
    else:
        ok("%s: image %s" % (where, ami))
        note("%s: image %s DeprecationTime %s" % (where, ami, img[2] or "none"))


sizes, deployment = sorted(config["sizes"]), config["deployment"]
# The sizes the listener runs: config.json's, a size the override names replaced whole (config.go LoadConfig), kept to "only" when set.
merged = dict(config["sizes"])
merged.update(override.get("sizes") or {})
only = override.get("only", config.get("only")) or []
merged = {k: v for k, v in merged.items() if not only or k in only}
# <deployment>-<size>-hib-<type> is a hibernated pool's template of a dispatch size that keeps one (hib.go hibTemplateName).
hib_types = {k: v.get("types") or [] for k, v in merged.items() if v.get("dispatch") and (v.get("hibernated") or 0) > 0}


def hib_of(name):
    """(size, type) a template's name reads as <deployment>-<size>-hib-<type> of one size of the merged config, or None."""
    for k in sorted(merged, key=len, reverse=True):
        p = deployment + "-" + k + "-hib-"
        if name.startswith(p) and len(name) > len(p):
            return k, name[len(p):]
    return None


def retire(region, t):
    """Deletes one retired template, when it is the release's own to delete (see the header): its id and name are read again first, and the name must
    start with superci-pull-, be a hibernated pool template of a size of this release's config, and name a type that size no longer launches."""
    global bad, gone, refused
    tid, listed = t["LaunchTemplateId"], t["LaunchTemplateName"]

    def refuse(why):
        global refused
        refused += 1
        print("refused  %s %s (%s): %s" % (region, listed, tid, why))

    r = aws("ec2", "describe-launch-templates", "--region", region, "--launch-template-ids", tid)
    now = ((r or {}).get("LaunchTemplates") or [None])[0]
    if now is None:
        return refuse("it could not be read again, so nothing is deleted")
    name = now["LaunchTemplateName"]
    if now["LaunchTemplateId"] != tid or name != listed:
        return refuse("it is now %s (%s), not what was listed" % (name, now["LaunchTemplateId"]))
    if not name.startswith("superci-pull-"):
        return refuse("its name does not start with superci-pull-")
    h = hib_of(name)
    if not h:
        return refuse("its name is not %s-<size>-hib-<type> of a size of this release's config" % deployment)
    if h[1] in (merged[h[0]].get("types") or []):
        return refuse("%s is a type its size %s still launches (hibernated or running): not retired by a release that keeps it" % (h[1], h[0]))
    if dry:
        gone += 1
        print("would delete  %s %s (%s): %s is not one of the types of its size %s" % (region, name, tid, h[1], h[0]))
        return
    if aws("ec2", "delete-launch-template", "--region", region, "--launch-template-id", tid) is None:
        bad = 1
        print("FAIL  %s %s (%s): delete-launch-template failed; delete it by hand: %s ec2 delete-launch-template --region %s --launch-template-id %s"
              % (region, name, tid, " ".join(A), region, tid))
        return
    gone += 1
    print("deleted  %s %s (%s): %s is not one of the types of its size %s" % (region, name, tid, h[1], h[0]))


for region in sorted(config["regions"]):
    pin = (config.get("image") or {}).get(region) if mode == "pin" else None
    if action == "check":
        commit_pin(region, pin)
    found = {}
    for flt in ("Name=tag:purpose,Values=superci-pull", "Name=launch-template-name,Values=superci-pull-*"):
        r = aws("ec2", "describe-launch-templates", "--region", region, "--filters", flt)
        if r is None:
            fail("%s: launch templates could not be listed (%s)" % (region, flt))
            continue
        for t in r.get("LaunchTemplates", []):
            # (superci's own plane, superci-<12 characters>-..., is another live system's, whatever its tags: not ours to retire.)
            if re.match(r"superci-[0-9a-z]{12}-", t["LaunchTemplateName"]):
                continue
            if t["LaunchTemplateName"].startswith("superci-pull-") or tag(t, "purpose") == "superci-pull":
                found[t["LaunchTemplateId"]] = t
    for t in sorted(found.values(), key=lambda t: t["LaunchTemplateName"]):
        name = t["LaunchTemplateName"]
        if tag(t, "superci-pull-deployment") not in (None, deployment):
            note("%s %s: a template of deployment %s, not %s; not checked" % (region, name, tag(t, "superci-pull-deployment"), deployment))
            continue
        d, l = t["DefaultVersionNumber"], t["LatestVersionNumber"]
        if re.fullmatch(r"superci-pull-identity-[a-z0-9-]+", name):
            kind = "identity"
        elif name == "superci-pull-listener":
            kind = "listener"
        elif name.startswith(deployment + "-") and name[len(deployment) + 1:] in sizes:
            kind = "dispatch"
        elif hib_of(name) and hib_of(name)[1] in hib_types.get(hib_of(name)[0], []):
            kind = "hib"
        elif hib_of(name) and hib_of(name)[1] in (merged[hib_of(name)[0]].get("types") or []):
            kind = "kept"  # the size keeps no pool now, but still launches the type: retire refuses it (see retire), so check does not fail it
        else:
            kind = "retired"
        if action == "retire":
            if kind in ("retired", "kept"):
                retire(region, t)
            continue
        if kind == "kept":
            if scope == "all":
                h = hib_of(name)
                note("%s %s (%s): kept for the next turn-on of the pool: its size %s keeps no hibernated pool (hibernated 0 or not a dispatch size) but still launches %s, "
                     "so retire does not delete it and the listener reuses it at the turn-on; its versions are not read" % (region, name, t["LaunchTemplateId"], h[0], h[1]))
            continue
        if kind == "retired":
            if scope == "all":
                h = hib_of(name)
                if h:
                    why = "%s is not one of the types of its size %s" % (h[1], h[0])
                else:
                    why = "no size of config.json, no identity host and no listener names it"
                fail("%s %s (%s, default v%s, latest v%s) is retired: %s; delete it by hand: %s ec2 delete-launch-template --region %s --launch-template-id %s"
                     % (region, name, t["LaunchTemplateId"], d, l, why, " ".join(A), region, t["LaunchTemplateId"]))
            continue
        if kind in ("dispatch", "hib") and scope != "all":
            continue
        if kind == "listener":
            listener(region, t)
            continue
        both = kind in ("dispatch", "hib")
        data = version_data(region, t, [d, l] if both else [d])
        if data is None or d not in data or (both and l not in data):
            fail("%s %s: its versions could not be read" % (region, name))
            continue
        vs = {n: x.get("ImageId") for n, x in data.items()}
        if kind == "identity":
            identity(region, name, d, vs[d], pin)
            continue
        pinned(region, name, d, "$Default", vs[d], pin)
        if kind == "hib":
            hib(region, name, d, "$Default", data[d])
        if both:
            pinned(region, name, l, "$Latest", vs[l], pin)
            if kind == "hib":
                hib(region, name, l, "$Latest", data[l])
    if scope == "all" and action == "check":
        names = {t["LaunchTemplateName"] for t in found.values()}
        for s in sizes:
            if deployment + "-" + s not in names:
                note("%s %s-%s: no template yet (the listener makes it at its start)" % (region, deployment, s))
        for s in sorted(hib_types):
            for ty in hib_types[s]:
                if "%s-%s-hib-%s" % (deployment, s, ty) not in names:
                    note("%s %s-%s-hib-%s: no template yet (the listener makes it at its start, for a type the region offers and EC2 can hibernate)" % (region, deployment, s, ty))
if action == "retire":
    print("retire: %d %s, %d refused%s" % (gone, "would be deleted" if dry else "deleted", refused, " (dry run: nothing deleted)" if dry else ""))
    sys.exit(bad)
print("launch templates ok: %s" % scope if not bad else "launch templates NOT ok: %s" % scope)
sys.exit(bad)
PY
