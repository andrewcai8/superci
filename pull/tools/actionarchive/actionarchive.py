#!/usr/bin/env python3
"""The action archives the machine image bakes: which `owner/repo@sha` a repository's workflows download, and whether the
checked-in list holds them all. Python 3 standard library; reads a repository, writes nothing but what `gen --out` is given.

    actionarchive.py gen   SOURCE [--remote MODE] [--out FILE]   the remote action pins of the repository, one owner/repo@sha a line
    actionarchive.py check SOURCE LIST [--remote MODE]           exit 1 and name each pin LIST lacks; exit 2 when SOURCE cannot be read

SOURCE is where the repository is read from, and only read:
    --dir  ROOT           a checkout (or a fixture): ROOT/.github and the local composites it names
    --git  REPO REF       a git repository at a ref, read with `git ls-tree` and `git show`
    --gh   OWNER/REPO REF the repository at GitHub through `gh api graphql`, without a clone

A pin is every remote `uses:` of a workflow or composite action under .github, and of the local composite actions they
name (`./path`, anywhere in the repository), followed through each remote composite action that is itself pinned. A path
action (`actions/cache/save@sha`) is the archive of its repository. A ref that is not a 40-hex sha (a tag, a branch) cannot
be baked, because the runner names its archive by the sha the API resolves: it is reported on stderr, never listed.
--remote says where a remote composite action's action.yml is read: `raw` (raw.githubusercontent.com, the default),
`none` (nested pins are not followed) or a directory laid out <owner>_<repo>/<sha>/<path>/action.yml.
"""
import json
import os
import re
import subprocess
import sys
import urllib.request

USES = re.compile(r"""^\s*(?:-\s+)?uses:\s*(?:"([^"]*)"|'([^']*)'|([^\s#]+))\s*(?:#.*)?$""")
PIN = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)((?:/[^@\s]+)?)@([^@\s]+)$")
SHA = re.compile(r"^[0-9a-f]{40}$")
LIST_LINE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
YAML = (".yml", ".yaml")


class Unreadable(Exception):
    pass


def uses_of(text):
    """The `uses:` values of one workflow or action file, in order."""
    out = []
    for line in text.splitlines():
        m = USES.match(line)
        if m:
            out.append(next(g for g in m.groups() if g is not None))
    return out


def archive_of(use):
    """('owner/repo', sha, path) for a remote step or composite use, or None for a local, docker or reusable-workflow ref.
    A ref that is not a sha comes back as (name, ref, path) with ref not matching SHA: the caller reports it."""
    if use.startswith("./") or use.startswith("docker://"):
        return None
    m = PIN.match(use)
    if not m:
        return None
    owner, repo, path, ref = m.groups()
    if path.startswith("/.github/workflows/"):  # a reusable workflow: the server expands it, no runner downloads it
        return None
    return owner + "/" + repo, ref, path.lstrip("/")


# --- sources ------------------------------------------------------------------------------------------------------------
class DirSource:
    def __init__(self, root):
        self.root = root

    def workflows(self):
        out = []
        base = os.path.join(self.root, ".github")
        for d, _, names in os.walk(base):
            for n in sorted(names):
                if n.endswith(YAML):
                    out.append(os.path.relpath(os.path.join(d, n), self.root))
        return sorted(out)

    def read(self, path):
        try:
            with open(os.path.join(self.root, path), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None


class GitSource:
    def __init__(self, repo, ref):
        self.repo, self.ref = repo, ref

    def _git(self, *args):
        try:
            return subprocess.run(["git", "-C", self.repo, *args], capture_output=True, text=True)
        except FileNotFoundError:
            raise Unreadable("git is not installed")

    def workflows(self):
        p = self._git("ls-tree", "-r", "--name-only", self.ref, ".github")
        if p.returncode != 0:
            raise Unreadable("git ls-tree %s .github: %s" % (self.ref, p.stderr.strip()))
        return sorted(n for n in p.stdout.splitlines() if n.endswith(YAML))

    def read(self, path):
        p = self._git("show", "%s:%s" % (self.ref, path))
        return p.stdout if p.returncode == 0 else None


class GhSource:
    """The repository at GitHub: one GraphQL call reads every file under .github (five levels), one more a file elsewhere."""

    def __init__(self, repo, ref):
        self.slug, self.ref = repo, ref
        self.owner, self.name = repo.split("/", 1)
        self.files = None

    def _graphql(self, query):
        try:
            p = subprocess.run(["gh", "api", "graphql", "-f", "query=" + query], capture_output=True, text=True)
        except FileNotFoundError:
            raise Unreadable("gh is not installed")
        if p.returncode != 0:
            raise Unreadable("gh api graphql: %s" % (p.stderr.strip() or p.stdout.strip()))
        data = json.loads(p.stdout)
        if data.get("errors"):
            raise Unreadable("gh api graphql: %s" % data["errors"][0].get("message"))
        return data["data"]["repository"]

    def _load(self):
        leaf = "name type object { ... on Blob { text isTruncated } }"
        level = leaf
        for _ in range(4):
            level = "name type object { ... on Blob { text isTruncated } ... on Tree { entries { %s } } }" % level
        q = 'query { repository(owner: "%s", name: "%s") { object(expression: "%s:.github") { ... on Tree { entries { %s } } } } }' % (
            self.owner, self.name, self.ref, level)
        obj = self._graphql(q)["object"]
        if obj is None:
            raise Unreadable("%s has no .github at %s" % (self.slug, self.ref))
        self.files = {}

        def walk(prefix, entries):
            for e in entries:
                path = prefix + "/" + e["name"]
                o = e.get("object") or {}
                if e["type"] == "blob" and path.endswith(YAML):
                    if o.get("isTruncated"):
                        raise Unreadable("%s is too large to read through GraphQL" % path)
                    self.files[path] = o.get("text")
                elif e["type"] == "tree":
                    if "entries" not in o:
                        raise Unreadable("%s is nested deeper than the query reads" % path)
                    walk(path, o["entries"])

        walk(".github", obj["entries"])

    def workflows(self):
        if self.files is None:
            self._load()
        return sorted(self.files)

    def read(self, path):
        if self.files is None:
            self._load()
        if path in self.files:
            return self.files[path]
        q = 'query { repository(owner: "%s", name: "%s") { object(expression: "%s:%s") { ... on Blob { text } } } }' % (
            self.owner, self.name, self.ref, path)
        obj = self._graphql(q)["object"]
        return obj.get("text") if obj else None


# --- remote composite actions ------------------------------------------------------------------------------------------
def remote_action_text(mode, name, sha, path):
    """The action.yml of a remote pin, or None when it cannot be read (the pin's own archive is then all there is to bake)."""
    if mode == "none":
        return None
    for fn in ("action.yml", "action.yaml"):
        sub = (path + "/" if path else "") + fn
        if mode == "raw":
            url = "https://raw.githubusercontent.com/%s/%s/%s" % (name, sha, sub)
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    return r.read().decode("utf-8")
            except Exception:
                continue
        else:
            p = os.path.join(mode, name.replace("/", "_"), sha, sub)
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    return f.read()
    return None


def is_composite(text):
    return re.search(r"^\s*using:\s*['\"]?composite['\"]?\s*(?:#.*)?$", text, re.M) is not None


def pins(source, remote="raw"):
    """(sorted set of 'owner/repo@sha', sorted list of unbakeable refs) for the repository the source reads."""
    found, unbakeable = set(), set()
    seen_local, seen_remote = set(), set()
    queue = list(source.workflows())

    def remote_pin(use):
        a = archive_of(use)
        if a is None:
            return
        name, ref, path = a
        if not SHA.match(ref):
            unbakeable.add(use)
            return
        found.add("%s@%s" % (name, ref))
        if (name, ref, path) in seen_remote:
            return
        seen_remote.add((name, ref, path))
        text = remote_action_text(remote, name, ref, path)
        if text and is_composite(text):
            for u in uses_of(text):  # a `./x` in a remote composite is the caller's workspace, not that repository
                remote_pin(u)

    while queue:
        path = queue.pop()
        if path in seen_local:
            continue
        seen_local.add(path)
        text = source.read(path)
        if text is None:
            continue
        for use in uses_of(text):
            if use.startswith("./"):
                d = os.path.normpath(use[2:])
                if d.endswith(YAML):
                    queue.append(d)
                else:
                    for fn in ("action.yml", "action.yaml"):
                        queue.append(os.path.join(d, fn))
            else:
                remote_pin(use)
    return sorted(found), sorted(unbakeable)


def read_list(path):
    out = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not LIST_LINE.match(line):
                raise SystemExit("%s:%d: not owner/repo@<40 hex>: %s" % (path, n, line))
            out.append(line)
    return out


def source_from(args):
    if args and args[0] == "--dir" and len(args) >= 2:
        return DirSource(args[1]), args[2:], "dir " + args[1]
    if args and args[0] == "--git" and len(args) >= 3:
        return GitSource(args[1], args[2]), args[3:], "git %s %s" % (args[1], args[2])
    if args and args[0] == "--gh" and len(args) >= 3:
        return GhSource(args[1], args[2]), args[3:], "gh %s %s" % (args[1], args[2])
    raise SystemExit(__doc__)


def take(args, flag):
    """Removes `flag VALUE` from args, returning (VALUE or None, the rest)."""
    if flag in args:
        i = args.index(flag)
        if i + 1 >= len(args):
            raise SystemExit("%s needs a value" % flag)
        return args[i + 1], args[:i] + args[i + 2:]
    return None, args


def main(argv):
    if len(argv) < 2 or argv[1] not in ("gen", "check"):
        raise SystemExit(__doc__)
    cmd = argv[1]
    remote, rest = take(argv[2:], "--remote")
    remote = remote or "raw"
    out, rest = take(rest, "--out")
    source, rest, what = source_from(rest)
    try:
        found, unbakeable = pins(source, remote)
    except Unreadable as e:
        print("actionarchive: cannot read the repository (%s): %s" % (what, e), file=sys.stderr)
        return 2
    for u in unbakeable:
        print("actionarchive: not baked (no sha to name its archive by): %s" % u, file=sys.stderr)
    if cmd == "gen":
        if rest:
            raise SystemExit(__doc__)
        if not found:
            print("actionarchive: %s holds no remote action pins" % what, file=sys.stderr)
            return 2
        text = ("# The action archives the machine image bakes (deploy/image-actions.sh): the remote actions the workflows of\n"
                "# megpt-mono pin, one owner/repo@sha a line. Written by tools/actionarchive/actionarchive.py gen, never by hand;\n"
                "# deploy/actions-drift.sh says when megpt-mono has pins this list lacks.\n") + "".join(p + "\n" for p in found)
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(text)
        else:
            sys.stdout.write(text)
        print("actionarchive: %d pins from %s" % (len(found), what), file=sys.stderr)
        return 0
    if len(rest) != 1:
        raise SystemExit(__doc__)
    have = set(read_list(rest[0]))
    missing = [p for p in found if p not in have]
    stale = sorted(have - set(found))
    for p in missing:
        print("missing %s" % p)
    for p in stale:
        print("stale   %s" % p)
    print("actionarchive: %d pins in %s, %d of them not in %s, %d in it that it does not pin" % (len(found), what, len(missing), rest[0], len(stale)))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
