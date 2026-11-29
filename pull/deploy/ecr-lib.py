"""What ecr-mirror.sh and ecr-sync.sh decide, apart from the calls they make (they make every call; this reads files only).

  python3 -I ecr-lib.py images <ecr-images.txt>
      the list's lines as "<name> <tag> <digest>", after checking each; exit 2 naming the first bad line
  python3 -I ecr-lib.py scope <repos.json>
      the repositories describe-repositories listed that ecr-mirror.sh keeps the lifecycle of (ecr-public/, dockerhub/)
  python3 -I ecr-lib.py plan <live dir> <deploy dir> <writes file>
      prints what differs between the live state ecr-mirror.sh read into <live dir> and the checked-in files, and writes
      the calls that make them agree to <writes file>, one shell-quoted argument list a line, in order; exit 4 when
      nothing differs, 3 when something differs that this must not change (printed with why)
"""
import json
import os
import re
import shlex
import sys

REGIONS = ("us-east-1", "us-east-2")
ROLE = "superci-pull-cache-machine"
POLICY = "ecr-mirror"
RULE_PREFIX = "ecr-public"
UPSTREAM = "public.ecr.aws"
COPIED = "dockerhub/"
SCOPE = (RULE_PREFIX + "/", COPIED)
MUTABILITY = "MUTABLE"  # a pull-through repository's tags move with the upstream's; a copied moving tag (stable) moves on a sync
ENCRYPTION = "AES256"
TAG = "Key=purpose,Value=superci-pull-cache"
TEMPLATE_DESCRIPTION = "superci: ECR Public's Docker official images, for the machines' Docker Hub mirror (pull/deploy/ecr-mirror.sh)"
TOKEN_NOTE = ('ecr:GetAuthorizationToken has no resource-level permission: AWS accepts it only on "*". The token it answers '
              "opens only what EcrRead and EcrPullThrough grant.")

COMPONENT = r"[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*"
NAME = re.compile(rf"^{COMPONENT}/{COMPONENT}$")
TAGRX = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def images(path):
    out, seen = [], set()
    for n, line in enumerate(open(path).read().split("\n"), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        f = line.split()
        why = None
        if len(f) != 3:
            why = "want <name> <tag> <digest>"
        elif not NAME.match(f[0]) or f[0].startswith("library/"):
            why = "the name is not a Docker Hub <namespace>/<name> (an official image comes through ECR Public, not this list)"
        elif not TAGRX.match(f[1]):
            why = "not a tag"
        elif not DIGEST.match(f[2]):
            why = "the digest is not sha256:<64 hex>"
        elif (f[0], f[1]) in seen:
            why = "listed twice"
        if why:
            sys.exit(f"{path}:{n}: {why}: {line!r}")
        seen.add((f[0], f[1]))
        out.append(f)
    return out


def norm(v):
    """A JSON value as its service means it: keys sorted, a list of strings a sorted set, one string the same as a list of one."""
    if isinstance(v, dict):
        return {k: norm(x) for k, x in sorted(v.items())}
    if isinstance(v, list):
        items = [norm(x) for x in v]
        if items and all(isinstance(x, str) for x in items):
            items = sorted(set(items))
            return items[0] if len(items) == 1 else items
        return items
    return v


def lifecycle(text):
    """A lifecycle policy as ECR means it: storageClass standard is the default it may add or leave out."""
    p = json.loads(text) if isinstance(text, str) else text
    for r in p.get("rules", []):
        if r.get("selection", {}).get("storageClass") == "standard":
            del r["selection"]["storageClass"]
    return norm(p)


def compact(v):
    return json.dumps(v, separators=(",", ":"), sort_keys=True)


def load(path, default=None):
    if not os.path.isfile(path):
        return default
    raw = open(path).read().strip()
    return json.loads(raw) if raw and raw != "null" else default


def scope(path):
    for r in load(path, {}).get("repositories", []):
        if r["repositoryName"].startswith(SCOPE):
            print(r["repositoryName"])


def safe(name):
    return name.replace("/", "%")


def plan(live, deploy, writes_path):
    want_lc = json.load(open(os.path.join(deploy, "ecr-lifecycle.json")))
    want_lc_n, want_lc_text = lifecycle(want_lc), compact(want_lc)
    names = sorted({COPIED + f[0] for f in images(os.path.join(deploy, "ecr-images.txt"))})
    writes, refused = [], []
    print(f"lifecycle (ecr-lifecycle.json, the template's and each repository's): {want_lc_text}")

    def write(*args):
        writes.append(" ".join(shlex.quote(a) for a in args))

    for r in REGIONS:
        print(r)
        rules = [x for x in load(os.path.join(live, f"rules-{r}.json"), {}).get("pullThroughCacheRules", [])]
        temps = [x for x in load(os.path.join(live, f"templates-{r}.json"), {}).get("repositoryCreationTemplates", [])]
        repos = {x["repositoryName"]: x for x in load(os.path.join(live, f"repos-{r}.json"), {}).get("repositories", [])}

        # The template first: the rule creates a repository at the first pull, and the template only applies to one created after it.
        t = next((x for x in temps if x.get("prefix", "").rstrip("/") == RULE_PREFIX), None)
        want_t = {"appliedFor": ["PULL_THROUGH_CACHE"], "imageTagMutability": MUTABILITY, "encryptionType": ENCRYPTION,
                  "lifecyclePolicy": want_lc_n, "description": TEMPLATE_DESCRIPTION}
        tmpl_args = ["--region", r, "--prefix", RULE_PREFIX, "--description", TEMPLATE_DESCRIPTION, "--applied-for", "PULL_THROUGH_CACHE",
                     "--image-tag-mutability", MUTABILITY, "--encryption-configuration", "encryptionType=" + ENCRYPTION, "--lifecycle-policy", want_lc_text]
        if t is None:
            print(f"  + creation template {RULE_PREFIX}/: for PULL_THROUGH_CACHE, {MUTABILITY}, {ENCRYPTION}, the lifecycle, no tags or role")
            write("ecr", "create-repository-creation-template", *tmpl_args)
        else:
            have = {"appliedFor": sorted(t.get("appliedFor", [])), "imageTagMutability": t.get("imageTagMutability"),
                    "encryptionType": (t.get("encryptionConfiguration") or {}).get("encryptionType"),
                    "lifecyclePolicy": lifecycle(t["lifecyclePolicy"]) if t.get("lifecyclePolicy") else None, "description": t.get("description")}
            diff = [k for k in want_t if norm(have[k]) != norm(want_t[k])]
            if diff:
                for k in diff:
                    print(f"  ~ creation template {RULE_PREFIX}/ {k}:\n      live {compact(have[k])}\n      file {compact(want_t[k])}")
                write("ecr", "update-repository-creation-template", *tmpl_args)
            else:
                print(f"  = creation template {RULE_PREFIX}/")
            for k in ("customRoleArn", "repositoryPolicy", "resourceTags"):
                if t.get(k):
                    print(f"    (the template also has {k}, which this leaves as it is)")

        rule = next((x for x in rules if x.get("ecrRepositoryPrefix") == RULE_PREFIX), None)
        if rule is None:
            print(f"  + pull-through rule {RULE_PREFIX} -> {UPSTREAM} (ECR Public needs no credential: no secret)")
            write("ecr", "create-pull-through-cache-rule", "--region", r, "--ecr-repository-prefix", RULE_PREFIX, "--upstream-registry-url", UPSTREAM)
        elif rule.get("upstreamRegistryUrl") != UPSTREAM or rule.get("credentialArn"):
            refused.append(f"{r}: the pull-through rule {RULE_PREFIX} reads {rule.get('upstreamRegistryUrl')}"
                           + (f" with {rule.get('credentialArn')}" if rule.get("credentialArn") else "")
                           + f", not {UPSTREAM} with no credential: delete it by hand if that is meant")
            print(f"  ! pull-through rule {RULE_PREFIX} -> {rule.get('upstreamRegistryUrl')} (refused)")
        else:
            print(f"  = pull-through rule {RULE_PREFIX} -> {UPSTREAM}")

        for n in names:
            if n not in repos:
                print(f"  + repository {n}: {MUTABILITY}, {ENCRYPTION}, tag purpose=superci-pull-cache")
                write("ecr", "create-repository", "--region", r, "--repository-name", n, "--image-tag-mutability", MUTABILITY,
                      "--encryption-configuration", "encryptionType=" + ENCRYPTION, "--tags", TAG)
            else:
                enc = (repos[n].get("encryptionConfiguration") or {}).get("encryptionType")
                if enc != ENCRYPTION:
                    refused.append(f"{r}: repository {n} is encrypted with {enc}, not {ENCRYPTION}, which a repository cannot change")
                if repos[n].get("imageTagMutability") != MUTABILITY:
                    print(f"  ~ repository {n} tags: {repos[n].get('imageTagMutability')} -> {MUTABILITY}")
                    write("ecr", "put-image-tag-mutability", "--region", r, "--repository-name", n, "--image-tag-mutability", MUTABILITY)
                else:
                    print(f"  = repository {n}")
        for n in sorted(set(names) | {x for x in repos if x.startswith(SCOPE)}):
            have = load(os.path.join(live, f"lifecycle-{r}-{safe(n)}.json"))
            have_n = lifecycle(have["lifecyclePolicyText"]) if have else None
            if have_n == want_lc_n:
                print(f"  = lifecycle {n}")
                continue
            print(f"  + lifecycle {n}" if have_n is None else f"  ~ lifecycle {n}:\n      live {compact(have_n)}\n      file {want_lc_text}")
            write("ecr", "put-lifecycle-policy", "--region", r, "--repository-name", n, "--lifecycle-policy-text", want_lc_text)
        for n in sorted(x for x in repos if x.startswith(COPIED) and x not in names):
            print(f"  (repository {n} is no longer in ecr-images.txt: left as it is, and its images expire 30 days after their last pull)")

    print(f"role {ROLE}, inline policy {POLICY}, live against pull/deploy/ecr-machine-policy.json"
          f" (the role's other inline policy, {ROLE}, is pull/cache/deploy/up.sh's: neither read nor written here)")
    if load(os.path.join(live, "role.json")) is None:
        refused.append(f"there is no role {ROLE}: pull/cache/deploy/up.sh makes it")
    want_p = json.load(open(os.path.join(deploy, "ecr-machine-policy.json")))
    have_p = load(os.path.join(live, "iam.json"))

    def stmts(d):
        return {s.get("Sid") or "(no Sid) " + compact(s): norm(s) for s in (d or {}).get("Statement", [])}

    lv, wv = stmts(have_p), stmts(want_p)
    pdiff = False
    for sid in sorted(set(lv) | set(wv)):
        if lv.get(sid) == wv.get(sid):
            print(f"  = {sid}")
            continue
        pdiff = True
        if sid not in lv:
            print(f"  + {sid}: {compact(wv[sid])}")
        elif sid not in wv:
            print(f"  - {sid}: {compact(lv[sid])}")
        else:
            print(f"  ~ {sid}:\n      live {compact(lv[sid])}\n      file {compact(wv[sid])}")
        if sid == "EcrToken" and sid in wv:
            print(f"      ({TOKEN_NOTE})")
    if have_p is not None and have_p.get("Version") != want_p.get("Version"):
        pdiff = True
        print(f"  ~ Version: live {have_p.get('Version')}, file {want_p.get('Version')}")
    if pdiff:
        write("iam", "put-role-policy", "--role-name", ROLE, "--policy-name", POLICY, "--policy-document", "file://" + os.path.join(deploy, "ecr-machine-policy.json"))

    if refused:
        for x in refused:
            print("refusing: " + x, file=sys.stderr)
        sys.exit(3)
    open(writes_path, "w").write("".join(w + "\n" for w in writes))
    sys.exit(0 if writes else 4)


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "images":
        for f in images(*args):
            print(" ".join(f))
    elif cmd == "scope":
        scope(*args)
    elif cmd == "plan":
        plan(*args)
    else:
        sys.exit(f"not a command: {cmd}")
