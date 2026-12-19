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

- `check-compat`: compare the public API of a package against its last release.
- `verify-release`: check that a release is complete everywhere it should be.
- `inventory`: list the PyPI versions of a package against GitHub tags, releases and signatures.
- `community-files`: compare the AI policy, the issue and pull request templates and the shared parts of `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md` and `stale.yml` in a checkout with the ones in this package.
- `conda-forge`: inspect and update the conda-forge feedstock of a package.
- `match-tag`: find the commit whose tracked files match a PyPI sdist byte for byte and create a signed tag for it.
- `sign`: sign the PyPI files of a GitHub release with GPG and Sigstore and attach the signatures. The Sigstore bundles come from the `sign.yml` workflow of the repository (copy `templates/sign.yml` to `.github/workflows/sign.yml`). `ppt sign` exits 3 when the default branch has no `sign.yml`, and `--sigstore-browser` signs with a browser login instead.
- `backfill`: give every PyPI version a tag, a release and signed files, rebuilding from the tag when PyPI has none.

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
