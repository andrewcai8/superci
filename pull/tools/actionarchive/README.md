# actionarchive

Lists the remote action pins a repository's workflows use, so the machine image can bake each action's archive
([Action archives](../../README.md#action-archives)), and says which pins a checked-in list lacks. Python 3 standard library;
it reads a repository and writes nothing but the file `gen --out` is given.

```
actionarchive.py gen   SOURCE [--remote MODE] [--out FILE]   one owner/repo@sha a line
actionarchive.py check SOURCE LIST [--remote MODE]           exit 1 and "missing <pin>" for each pin LIST lacks; exit 2: SOURCE unreadable
  SOURCE: --dir ROOT | --git REPO REF | --gh OWNER/REPO REF
python3 -I pull/tools/actionarchive/test_actionarchive.py
```

A pin is a remote `uses:` in a file under `.github`, in a local composite action it names (`./path`, at any path in the
repository, nested to any depth) and in a remote composite action's own steps (its `action.yml` at the pinned sha is read from
raw.githubusercontent.com; `--remote none` skips that, `--remote DIR` reads `DIR/<owner>_<repo>/<sha>/<path>/action.yml`).
`actions/cache/save@sha` is the archive of `actions/cache`. Skipped: `./` and `docker://` refs, a remote reusable workflow, and a
ref that is not a 40-hex sha (a tag or branch: the runner names the archive by the sha the API resolves, so nothing can be
baked ahead of it; said on stderr). `testdata/` is a fixture repository with each of these.

Measured Nov 29 against megpt-mono `main`: `--git` and `--gh` both give the 32 pins of `v4/actioncache/actions-pinned.tsv`, with
`--remote raw` finding no nested remote pin.
