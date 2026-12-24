# python-project-tools

`ppt` is the release tooling behind the release-python-package skill. It
checks a package against its last release, verifies a published release and
handles the conda-forge feedstock, so those steps run as tested code instead
of as prose a model has to follow.

## Install

```bash
uv tool install --editable ~/workspace/python-project-tools
```

## Verifying a release

Releases signed with `ppt sign` carry GPG signatures and Sigstore bundles.
[VERIFY.md](https://github.com/WoLpH/python-project-tools/blob/master/VERIFY.md)
shows how to check them.

## Commands

- `check-compat`: compare the public API of a package against its last release, run the old test suite on the new code and check old-style calls under five type checkers.
- `check-perf`: measure time, peak memory and import time of a package against its last release.
- `verify-release`: check that a release is complete everywhere it should be.
- `inventory`: list the PyPI versions of a package against GitHub tags, releases and signatures.
- `community-files`: compare the AI policy, the issue and pull request templates and the shared parts of `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md` and `stale.yml` in a checkout with the ones in this package.
- `conda-forge`: inspect and update the conda-forge feedstock of a package.
- `match-tag`: find the commit whose tracked files match a PyPI sdist byte for byte and create a signed tag for it.
- `sign`: sign the PyPI files of a GitHub release with GPG and Sigstore and attach the signatures. The Sigstore bundles come from the `sign.yml` workflow of the repository (copy `templates/sign.yml` to `.github/workflows/sign.yml`). `ppt sign` exits 3 when the default branch has no `sign.yml`, and `--sigstore-browser` signs with a browser login instead.
- `backfill`: give every PyPI version a tag, a release and signed files, rebuilding from the tag when PyPI has none.

### Typing compatibility

`ppt check-compat --typed-use FILE` checks a file of calls written against
the last release under mypy, pyright, basedpyright, ty and pyrefly, once
against the old release and once against the working tree. The rule is no
new error against the release, per checker. A package that already has
errors on both sides passes, because those errors were there for its users
before the change:

```python
import spamutils


class Eggs(spamutils.Spam):
    def cook(self, minutes: int) -> str:
        return super().cook(minutes)


count: int = spamutils.to_int('123', default=0)
```

The file uses the package the old way: the old parameter names, the old
return type assigned to an annotated variable, a subclass that overrides a
method with the old signature. Its home in a package's repository is
`tests/typed_use.py`, where the repository's own type checkers see it too. A diagnostic that only the working tree
gives is a `BREAK`, keyed on checker, line and rule. An import that only
the working tree cannot resolve is a `BREAK` as well. A new diagnostic of a
checker's deprecation rule is a `WARN`, since a deprecation still works.

A check that did not really run is a `SKIP` with the reason and never "no
new errors". Each checker gets a control file with one import that cannot
resolve and one plain type error, and the copy of the typed-use file that
it reads ends in a planted type error. A checker that does not report all
of those, or cannot resolve the package, is a `SKIP`. A comment that
steers a type checker (`# type: ignore`, `# mypy:`, `# pyright:`,
`# basedpyright:`, `# pyrefly:`, `# ty:`) is a `SKIP` for every checker
that reads it, because a rule that is off on both sides hides the break it
should find. The other checkers still report. A plain `# type: ignore`
skips all five, `# type: ignore[code]` skips every checker but ty,
`# pyright:` skips pyright and basedpyright, and `# mypy:`, `# pyrefly:`
and `# ty:` skip the one they name. So when a comment is the last resort,
the comment of the one checker that needs it costs the least. The file
itself is a `SKIP` for the whole typing check in two cases:

- it never imports the package, because it would be clean on both sides
  whatever changed
- the venv holds its own copy of the package through a dependency

A typed-use file should not end in a module-level call that never returns,
such as `sys.exit(main())`, because the planted error is then unreachable.
Without `--typed-use` the typing check is one `SKIP` line.

### Performance

`ppt check-perf --against 4.1.0 --workload benchmarks/workload.py` runs a
workload against the last release and the working tree. A slowdown is a
loss of more than five percent in time, peak memory or import time that
shows in at least two of three rounds, and it ends the command with exit
status 1. A metric that looks slow is measured a second time, because a
busy machine can make unchanged code read as slow once: confirmed, it is a
`SLOW` finding that shows both measurements, and not confirmed it is an
`INFO` line that never fails the check. The workload is a plain file in the
package's own repository:

```python
import spamutils

WORKLOAD = {
    'spamutils.to_int': lambda: spamutils.to_int('spam 123 eggs'),
    'spamutils.to_int [default]': lambda: spamutils.to_int('spam', default=1),
}
```

A key is a public name, with an optional label in square brackets for a
second input. Set-up at module level is not timed. A workload without
cases is exit status 2, because nothing of the package was measured.

`--require NAME` names a public name that must have a measured case on
every Python. A name without a case, or whose cases were all skipped, is a
`MISSING` finding that fails the check. `--require-file FILE` reads the
names from JSON: the `require` list of an object, its `probe` list when
there is no `require`, or a plain list.

A case is an `ADD`, measured on the working tree alone, only when its
public name does not exist in the old release and does exist in the working
tree. A case that raises on the old release for any other reason is a
`SKIP`, since an old release that could not run is not a new function. An
increase in peak memory of less than 1024 bytes is never a slowdown.

A slowdown that was accepted on purpose goes into the workload file, next
to `WORKLOAD`, with the release it was accepted against and the reason:

```python
ACCEPTED = {
    'spamutils.to_int [default]': ('4.1.0', 'trades time for memory, #12'),
}
```

Against that release the case is an `ACCEPTED` finding, which never fails
the check. Against any other release the entry does nothing, so an
acceptance ends with the next release without anyone removing it.

The import of the package runs no case, so a slower import is accepted
under the subject the report prints for it:

```python
ACCEPTED = {
    'import spamutils': ('4.1.0', 'two more converters, #9'),
}
```

The report names the build of every interpreter it measured on, and the
check stops with exit status 2 on a build for another architecture than the
machine's own, such as an x86_64 Python that runs translated on Apple
silicon, and on a free-threaded build that `--python` did not ask for with
a `t` as in `--python 3.14t`, because timings on either say nothing about
the release.

Both commands take `--fail-on-skip`, which makes any `SKIP` an exit status
of 1, for callers that treat a check that did not run as a failure, and
`--fail-on-warn`, which does the same for a `WARN`.

`ppt backfill --batch FILE` backfills several packages in one run and needs a
single Sigstore browser login for all of them. The file lists one
`PACKAGE CHECKOUT_PATH` pair per line, with an absolute path (`~` is
expanded), and skips blank lines and lines starting with `#`. Each package
runs its checks and releases in turn, then every Sigstore bundle is made in
one go, then each package prints its report and a summary table closes the
run. A package that is refused or stops does not stop the others. The exit
status is the worst of all packages. `--only`, `--repo` and `--checkout`
name one package, so they are refused together with `--batch`.

`ppt community-files CHECKOUT...` lists every shared file or block that is
missing or different, and exits 1 when it finds one. With `--write` it updates
them in the checkout, and committing the result is up to you. The texts live in
`python_project_tools/community_templates`, so a change to the policy is made
there first. A shared block sits between two marker comments, `ppt-begin: NAME`
and `ppt-end: NAME`, and the text around the markers belongs to the repository.
A missing marker is reported and never added, because the command can't know
where in the file the block should go.

`AGENTS.md` has one shared block with the rules for AI agents that are the
same in every package. Below the block a repository adds what only applies
there, such as a build step that is easy to get wrong. `CLAUDE.md` is a whole
file that imports `AGENTS.md`, for Claude Code. The terms are defined in
[GLOSSARY.md](https://github.com/wolph/python-project-tools/blob/master/GLOSSARY.md).

Sigstore signing runs `python_project_tools/sigstore_signer.py` inside the
pinned `sigstore==4.5.1` environment instead of `sigstore sign`, which signs
every file at once and was rate limited by the public instance (HTTP 429
from Rekor and the timestamp authority) on a batch of 1247 files. The script
signs three files at a time, each worker half a second between its files,
backs off on 429 and 5xx answers with every worker paused, and writes each
bundle as soon as it exists. The identity token lives about ten minutes, so
when it expires the script prints `ppt: Sigstore login needed again, N files
left` and opens the browser login again, six logins per run at most, each
waiting fifteen minutes for the browser. When it runs out of logins, no
login arrives or the rate limit persists it stops. Every bundle written by
then is uploaded, a release gets its footer once it has a bundle for every
file, and the next run signs only what is missing.
