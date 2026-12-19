"""``ppt community-files``: the policy and templates every repository shares.

The source of the shared texts is ``community_templates`` in this package.
Some become a whole file in the repository. The others are a block between
two marker lines in a file that also has text of its own, such as
CONTRIBUTING.md or AGENTS.md. Text outside the markers is never changed.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.resources
import pathlib
import re
import subprocess
import sys

from python_project_tools import common

TEMPLATES: str = 'community_templates'
CONTRIBUTING: str = 'CONTRIBUTING.md'

# Target path in the repository: template name. A template never has the
# name of a file that agents load as instructions, or they would follow it
# while working on this package.
FILES: dict[str, str] = {
    'AI_POLICY.md': 'AI_POLICY.md',
    # Claude Code reads CLAUDE.md and no AGENTS.md, so this one imports it.
    'CLAUDE.md': 'claude-import.md',
    '.github/PULL_REQUEST_TEMPLATE.md': 'PULL_REQUEST_TEMPLATE.md',
    '.github/ISSUE_TEMPLATE/config.yml': 'config.yml',
    '.github/ISSUE_TEMPLATE/bug_report.yml': 'bug_report.yml',
    '.github/ISSUE_TEMPLATE/feature_request.yml': 'feature_request.yml',
}

# Target path in the repository: block name: template name.
BLOCKS: dict[str, dict[str, str]] = {
    'AGENTS.md': {'agents': 'agent-instructions.md'},
    CONTRIBUTING: {
        'reporting': 'contributing-reporting.md',
        'formatting': 'contributing-formatting.md',
        'ai-use': 'contributing-ai-use.md',
        'pull-requests': 'contributing-pull-requests.md',
    },
    'SECURITY.md': {'ai-reports': 'security-reports.md'},
    '.github/workflows/stale.yml': {
        'needs-author-reply': 'needs-author-reply.yml',
    },
}

# The sections every CONTRIBUTING.md has, in this order. A repository can put
# sections of its own anywhere between them.
HEADINGS: tuple[str, ...] = (
    'Reporting bugs',
    'Setting up',
    'Running the tests',
    'Automatic formatting',
    'AI use',
    'Pull requests',
)

# GitHub shows these next to the issue forms, or instead of them.
OBSOLETE: tuple[str, ...] = (
    'ISSUE_TEMPLATE.md',
    '.github/ISSUE_TEMPLATE.md',
    'docs/ISSUE_TEMPLATE.md',
)


class CommunityError(Exception):
    """A checkout or a marker that can't be handled."""


@dataclasses.dataclass(frozen=True)
class Project:
    """The values a template can refer to."""

    package: str
    repo: str
    branch: str

    def render(self, template: str) -> str:
        """Read a template and fill in the values of this project."""
        text: str = (
            importlib.resources.files('python_project_tools')
            .joinpath(TEMPLATES)
            .joinpath(template)
            .read_text(encoding='utf-8')
        )
        values: dict[str, str] = {
            '@PACKAGE@': self.package,
            '@REPO@': self.repo,
            '@BRANCH@': self.branch,
        }
        for placeholder, value in values.items():
            text = text.replace(placeholder, value)
        return text


def read_project(root: pathlib.Path, branch: str) -> Project:
    """Find the package name and the GitHub repository of a checkout."""
    package: str = common.read_package_name(root)
    if not package:
        raise CommunityError(f'{root}: no package name in pyproject.toml')
    done: subprocess.CompletedProcess[str] = common.run(
        ['git', 'remote', 'get-url', 'origin'], cwd=root
    )
    found: re.Match[str] | None = re.search(
        r'github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$', done.stdout.strip()
    )
    if done.returncode != 0 or found is None:
        raise CommunityError(f'{root}: origin is not a GitHub repository')
    # A remote can have an old name or other capitals and still work, but then
    # the links would differ between two checkouts of the same repository.
    info: object | None = common.gh_json(['api', f'repos/{found.group(1)}'])
    if not isinstance(info, dict) or 'full_name' not in info:
        raise CommunityError(f'{root}: gh cannot read {found.group(1)}')
    return Project(package, str(info['full_name']), branch)


def _marker_line(lines: list[str], kind: str, name: str) -> int | None:
    """The index of a begin or end marker, or None when there is none."""
    marker: str = f'ppt-{kind}: {name}'
    found: list[int] = [
        index
        for index, line in enumerate(lines)
        if line.strip() in {f'<!-- {marker} -->', f'# {marker}'}
    ]
    if len(found) > 1:
        raise CommunityError(f'{marker!r} is in the file {len(found)} times')
    return found[0] if found else None


def replace_block(text: str, name: str, body: str) -> str | None:
    """Put ``body`` between the markers of a block, None without markers."""
    lines: list[str] = text.splitlines(keepends=True)
    begin: int | None = _marker_line(lines, 'begin', name)
    end: int | None = _marker_line(lines, 'end', name)
    if begin is None and end is None:
        return None
    if begin is None or end is None or end < begin:
        raise CommunityError(f'block {name!r} needs a begin and an end marker')
    return ''.join(lines[: begin + 1]) + body + ''.join(lines[end:])


def _store(
    path: pathlib.Path,
    name: str,
    wanted: str,
    current: str | None,
    write: bool,
) -> common.Result:
    """Compare one file or block, and write the file when asked to."""
    if current == wanted:
        return common.Result(name, 'PASS', 'up to date')
    problem: str = 'missing' if current is None else 'differs'
    if not write:
        return common.Result(name, 'FAIL', problem)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(wanted, encoding='utf-8', newline='\n')
    return common.Result(name, 'EDIT', f'written, was: {problem}')


def _read(path: pathlib.Path) -> str | None:
    return path.read_text(encoding='utf-8') if path.is_file() else None


def check_files(
    root: pathlib.Path, project: Project, write: bool
) -> list[common.Result]:
    """Compare the files that are the same in every repository."""
    return [
        _store(
            root / target,
            target,
            project.render(template),
            _read(root / target),
            write,
        )
        for target, template in FILES.items()
    ]


def check_blocks(
    root: pathlib.Path, project: Project, write: bool
) -> list[common.Result]:
    """Compare the shared blocks in files with text of their own.

    A file or marker that is missing is reported and never added, because
    only a person can say where in the file the block belongs.
    """
    results: list[common.Result] = []
    for target, blocks in BLOCKS.items():
        path: pathlib.Path = root / target
        for block, template in blocks.items():
            name: str = f'{target} [{block}]'
            current: str | None = _read(path)
            if current is None:
                results.append(common.Result(name, 'FAIL', 'no such file'))
                continue
            try:
                wanted: str | None = replace_block(
                    current, block, project.render(template)
                )
            except CommunityError as error:
                results.append(common.Result(name, 'FAIL', str(error)))
                continue
            if wanted is None:
                evidence: str = (
                    f'add the lines "ppt-begin: {block}" and '
                    f'"ppt-end: {block}" as comments'
                )
                results.append(common.Result(name, 'FAIL', evidence))
                continue
            results.append(_store(path, name, wanted, current, write))
    return results


def check_headings(root: pathlib.Path) -> common.Result:
    """Check that CONTRIBUTING.md has the fixed sections in order."""
    name: str = f'{CONTRIBUTING} sections'
    text: str = _read(root / CONTRIBUTING) or ''
    # A line such as "## comment" in a code block is not a heading.
    prose: str = re.sub(r'^( *)(```+).*?^\1\2 *$', '', text, flags=re.M | re.S)
    found: list[str] = [
        heading
        for heading in re.findall(r'^## (.+?) *$', prose, flags=re.M)
        if heading in HEADINGS
    ]
    if found == list(HEADINGS):
        return common.Result(name, 'PASS', 'in order')
    return common.Result(
        name,
        'FAIL',
        f'expected {", ".join(HEADINGS)}, found {", ".join(found) or "none"}',
    )


def check_obsolete(root: pathlib.Path) -> list[common.Result]:
    """Report the old issue templates that the forms replace."""
    return [
        common.Result(target, 'FAIL', 'replaced by the issue forms, delete it')
        for target in OBSOLETE
        if (root / target).is_file()
    ]


def check(root: pathlib.Path, branch: str, write: bool) -> list[common.Result]:
    """Run every check on one checkout."""
    project: Project = read_project(root, branch)
    return [
        *check_files(root, project, write),
        *check_blocks(root, project, write),
        check_headings(root),
        *check_obsolete(root),
    ]


def main(argv: list[str]) -> int:
    """Run ``ppt community-files``: 0 up to date, 1 differences, 2 error."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog='ppt community-files',
        description=(
            'Compare the AI policy, the issue and pull request templates and '
            'the shared parts of AGENTS.md, CONTRIBUTING.md, SECURITY.md and '
            'stale.yml with the ones in ppt.'
        ),
    )
    parser.add_argument(
        'checkouts',
        nargs='*',
        type=pathlib.Path,
        default=[pathlib.Path('.')],
        metavar='CHECKOUT',
    )
    parser.add_argument(
        '--write',
        action='store_true',
        help='update the files in the checkout, without committing them',
    )
    parser.add_argument(
        '--branch',
        default='develop',
        help='the branch pull requests go to (default: %(default)s)',
    )
    args: argparse.Namespace = parser.parse_args(argv)
    status: int = 0
    for root in args.checkouts:
        print(f'{root}:')  # noqa: T201
        try:
            results: list[common.Result] = check(root, args.branch, args.write)
        except CommunityError as error:
            print(f'community-files: {error}', file=sys.stderr)  # noqa: T201
            status = 2
            continue
        for result in results:
            print(f'  {result.status} {result.name}: {result.evidence}')  # noqa: T201
        if any(result.status == 'FAIL' for result in results):
            status = max(status, 1)
    return status
