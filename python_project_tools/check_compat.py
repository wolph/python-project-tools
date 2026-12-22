"""Check the working tree against the last release for anything that breaks users.

Five checks, each against the released artefacts rather than the git history:

* api: the public surface of the old and the new wheel, imported side by side
  on every Python asked for, compared name by name and parameter by parameter.
* tests: the test suite of the old release, run against the new code. A test
  that passes on the old release and fails on the new one is a break.
* metadata: Requires-Python, dependency ranges, extras and entry points of the
  two wheels.
* griffe: ``griffe check`` against the release tag, a static second opinion
  whose extra findings are reported as warnings.
* typing: the file given with ``--typed-use``, which uses the package the way
  the old release accepted, checked by mypy, pyright, basedpyright, ty and
  pyrefly against the old and the new tree. An error that only the new tree
  gets is a break. Without the file the check is reported as skipped.

Run from the checkout. The interpreters under test can be older, down to
3.9::

    ppt check-compat --against 4.1.0
        [--from auto|pypi|tag] [--tag v4.1.0] [--python 3.10 --python 3.14]
        [--skip api,tests,metadata,griffe,typing] [--typed-use typed_use.py]
        [--json findings.json] [--keep] [--fail-on-skip] [--fail-on-warn]

Exit status 1 means at least one break, 2 means the check could not run.
With ``--fail-on-skip`` a skipped check is exit status 1 as well, and with
``--fail-on-warn`` a warning is.
"""  # noqa: D415, E501

from __future__ import annotations

import argparse
import configparser
import dataclasses
import email.parser
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import zipfile

from python_project_tools import api_manifest, compat_rules, compat_typing
from python_project_tools.compat_rules import Finding
from python_project_tools.release_trees import (
    Pair,
    Release,
    SetupError,
    build_new_wheel,
    install_pair,
    must,
    project_name,
    resolve_release,
    run,
    site_dirs,
    tag_exists,
    top_level_names,
    unpack_sdist,
)

__all__ = ['SetupError', 'site_dirs', 'unpack_sdist']

PYTEST_CONFIGS: tuple[str, ...] = (
    'pytest.ini',
    'pyproject.toml',
    'setup.cfg',
    'tox.ini',
)
SUITE: str = 'old test suite'
# The time a run took differs per run and per Python, and would keep the same
# result on two interpreters from merging into one line.
PYTEST_DURATION: re.Pattern[str] = re.compile(r' in [0-9.]+s( \([0-9:]+\))?$')


def wheel_metadata(wheel: pathlib.Path) -> dict[str, object]:
    """Requires-Python, Requires-Dist, extras and entry points of a wheel."""
    with zipfile.ZipFile(wheel) as archive:
        info: str = next(
            n for n in archive.namelist() if n.endswith('.dist-info/METADATA')
        )
        message = email.parser.Parser().parsestr(archive.read(info).decode())
        points_name: str = info.replace('METADATA', 'entry_points.txt')
        points_text: str = (
            archive.read(points_name).decode()
            if points_name in archive.namelist()
            else ''
        )
    parser: configparser.ConfigParser = configparser.ConfigParser(
        delimiters=('=',), interpolation=None
    )
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # ty: ignore[invalid-assignment]
    parser.read_string(points_text)
    return {
        'requires_python': message.get('Requires-Python'),
        'requires_dist': message.get_all('Requires-Dist') or [],
        'extras': message.get_all('Provides-Extra') or [],
        'entry_points': {
            group: dict(parser[group]) for group in parser.sections()
        },
    }


def manifest(
    python: pathlib.Path, target: pathlib.Path, names: list[str]
) -> dict[str, object]:
    """The API manifest of the packages installed in target.

    The interpreter runs with -S, so no .pth file of the venv runs and
    the packages under test can only come from target. Their dependencies
    live in the venv, whose site-packages directories are passed by name.
    """
    packages: list[str] = [
        arg for name in names for arg in ('--package', name)
    ]
    sites: list[str] = [
        arg for site in site_dirs(python) for arg in ('--site', str(site))
    ]
    done: subprocess.CompletedProcess[str] = must(
        [
            str(python),
            '-I',
            '-S',
            str(pathlib.Path(api_manifest.__file__)),
            '--path',
            str(target),
            *sites,
            *packages,
        ],
        cwd=target,
    )
    return json.loads(done.stdout)


def prepare_old_tests(
    release: Release, names: list[str], work: pathlib.Path
) -> pathlib.Path | None:
    """A copy of the old source tree with the package removed, so its tests import the code under test."""  # noqa: E501
    tests: pathlib.Path = work / 'old-tests'
    shutil.copytree(release.source, tests, symlinks=True)
    for name in names:
        for candidate in (
            tests / name,
            tests / 'src' / name,
            tests / f'{name}.py',
            tests / 'src' / f'{name}.py',
        ):
            if candidate.is_dir():
                shutil.rmtree(candidate)
            elif candidate.exists():
                candidate.unlink()
    found: bool = any(
        path.name.startswith('test') or path.name.endswith('_test.py')
        for path in tests.rglob('*.py')
    )
    return tests if found else None


def pytest_args(python: pathlib.Path, tests: pathlib.Path) -> list[str]:
    """Arguments that run the old suite as configured, minus coverage gates and caching."""  # noqa: E501
    args: list[str] = [
        '-m',
        'pytest',
        '-q',
        '-rfE',
        '--no-header',
        # After the project's own addopts, so it wins over a --color=yes there.
        '--color=no',
        '-p',
        'no:cacheprovider',
    ]
    configs: str = ''.join(
        (tests / name).read_text(errors='replace')
        for name in PYTEST_CONFIGS
        if (tests / name).exists()
    )
    has_cov: bool = (
        run([str(python), '-c', 'import pytest_cov']).returncode == 0
    )
    if '--cov' in configs and has_cov:
        args.append('--no-cov')
    return args


def run_suite(
    python: pathlib.Path,
    tests: pathlib.Path,
    target: pathlib.Path,
    nodes: list[str] | None = None,
) -> tuple[int, set[str], str]:
    """Run the old suite, or some of its tests, against the package in target.

    Returns the exit status, the failing node ids and the tail of the output.
    """
    env: dict[str, str] = {
        **os.environ,
        'PYTHONPATH': str(target),
        'PYTHONHASHSEED': '0',
        'NO_COLOR': '1',
    }
    # A coloured summary starts every line with an escape code, which hides
    # the FAILED prefix the failing tests are read from.
    for name in ('PYTEST_ADDOPTS', 'FORCE_COLOR', 'PY_COLORS'):
        env.pop(name, None)
    cmd: list[str] = [str(python), *pytest_args(python, tests), *(nodes or [])]
    done: subprocess.CompletedProcess[str] = run(cmd, cwd=tests, env=env)
    failed: set[str] = set()
    for line in done.stdout.splitlines():
        if line.startswith(('FAILED ', 'ERROR ')):
            failed.add(line.split(' ', 1)[1].split(' - ')[0].strip())
    # pytest reports a usage or collection error on stderr with nothing on
    # stdout, and a reason that reads as empty hides why the suite was skipped.
    output: str = done.stdout.strip() or done.stderr.strip()
    tail: str = ' | '.join(output.splitlines()[-3:]) or '(no output)'
    return done.returncode, failed, tail


def summary_line(tail: str) -> str:
    """The count line that ends a pytest run, without the time it took.

    The project's own addopts can cancel the -q of pytest_args, and pytest
    then draws a rule of equals signs around the line.
    """
    return PYTEST_DURATION.sub('', tail.rsplit(' | ', 1)[-1].strip('= '))


def unreadable_failure(
    label: str, new_rc: int, old_rc: int, new_tail: str
) -> Finding:
    """The finding for a run that failed without naming a failing test.

    A crash of the interpreter or a killed run leaves no FAILED line. The
    status alone still tells the two releases apart when the old one passes.
    """
    if old_rc == 0:
        return Finding(
            'break',
            label,
            SUITE,
            f'exits with status {new_rc} on the new code, passes on the old '
            f'release, no failing test could be read: {new_tail}',
        )
    return Finding(
        'skip',
        label,
        SUITE,
        f'exits with status {new_rc} on the new code and with status '
        f'{old_rc} on the old release, no failing test could be read: '
        f'{new_tail}',
    )


def test_findings(
    python: pathlib.Path,
    tests: pathlib.Path,
    old: pathlib.Path,
    new: pathlib.Path,
    label: str,
) -> list[Finding]:
    """Breaks found by the old release's own test suite."""
    new_rc, new_failed, new_tail = run_suite(python, tests, new)
    if new_rc == 0:
        # A line for a pass as well, so that a suite that passed, one whose
        # tests were all skipped and one that never ran read differently.
        passed: str = f'passes on the new code: {summary_line(new_tail)}'
        return [Finding('info', label, SUITE, passed)]
    if new_rc == 5:
        return [Finding('skip', label, SUITE, 'no tests collected')]
    old_rc, old_failed, old_tail = run_suite(python, tests, old)
    if new_rc in (2, 3, 4) and old_rc in (0, 1):
        return [
            Finding(
                'break',
                label,
                SUITE,
                f'no longer runs against the new code: {new_tail}',
            )
        ]
    if new_rc in (2, 3, 4) or old_rc in (2, 3, 4):
        return [Finding('skip', label, SUITE, f'cannot run here: {old_tail}')]
    if not new_failed:
        return [unreadable_failure(label, new_rc, old_rc, new_tail)]
    out: list[Finding] = confirm(
        python, tests, old, new, sorted(new_failed - old_failed), label
    )
    for node in sorted(new_failed & old_failed):
        out.append(  # noqa: PERF401
            Finding('warn', label, node, 'fails on the old release as well')
        )
    # Every failing test gave a finding above. Should that ever stop being
    # true, a failed run still must not read as a pass.
    return out or [unreadable_failure(label, new_rc, old_rc, new_tail)]


def unconfirmed(
    label: str, node: str, new_rc: int, old_rc: int, new_tail: str
) -> Finding:
    """The finding for a candidate break whose rerun named no failing test.

    Such a rerun says nothing about the test, so it cannot count as a run
    that passed. The exit status decides, as it does for the whole suite.
    """
    if old_rc == 0:
        return Finding(
            'break',
            label,
            node,
            f'failed on the new code, and its rerun exits with status '
            f'{new_rc} on the new code, passes on the old release, no '
            f'failing test could be read: {new_tail}',
        )
    return Finding(
        'skip',
        label,
        node,
        'failed on the new code, but the rerun that tells a break from a '
        f'flaky test exits with status {new_rc} on the new code and with '
        f'status {old_rc} on the old release, no failing test could be '
        f'read: {new_tail}',
    )


def rerun_verdict(
    label: str, node: str, new_fails: int, old_fails: int
) -> Finding:
    """A break when the test failed every run on the new code only, else flaky."""  # noqa: E501
    if new_fails == 3 and old_fails == 0:
        return Finding(
            'break',
            label,
            node,
            'passes on the old release, fails on the new code (3 of 3 runs)',
        )
    return Finding(
        'warn',
        label,
        node,
        f'flaky: failed {new_fails} of 3 runs on the new code, '
        f'{old_fails} of 3 on the old release',
    )


def confirm(
    python: pathlib.Path,
    tests: pathlib.Path,
    old: pathlib.Path,
    new: pathlib.Path,
    nodes: list[str],
    label: str,
) -> list[Finding]:
    """Rerun candidate breaks twice on each side, so a flaky test is not reported as a break."""  # noqa: E501
    if not nodes:
        return []
    new_fails: dict[str, int] = dict.fromkeys(nodes, 1)
    old_fails: dict[str, int] = dict.fromkeys(nodes, 0)
    for _ in range(2):
        new_rc, new_failed, new_tail = run_suite(python, tests, new, nodes)
        old_rc, old_failed, _ = run_suite(python, tests, old, nodes)
        if new_rc != 0 and not (new_rc == 1 and new_failed):
            # A crash, or a node id that pytest does not find again, leaves
            # no failing test to count. Counting it as a run that passed
            # would turn a break into a flaky test.
            return [
                unconfirmed(label, node, new_rc, old_rc, new_tail)
                for node in nodes
            ]
        for node in nodes:
            new_fails[node] += node in new_failed
            old_fails[node] += node in old_failed
    return [
        rerun_verdict(label, node, new_fails[node], old_fails[node])
        for node in nodes
    ]


def per_python(
    checkout: pathlib.Path,
    python: str | None,
    release: Release,
    new_wheel: pathlib.Path,
    names: list[str],
    skip: set[str],
    work: pathlib.Path,
    tests: pathlib.Path | None,
    typed_use: pathlib.Path | None = None,
) -> list[Finding]:
    """The api, tests and typing checks on one interpreter."""
    pair: Pair = install_pair(checkout, python, release, new_wheel, work)
    interpreter: pathlib.Path = pair.python
    version: str = pair.version
    old_target: pathlib.Path = pair.old
    new_target: pathlib.Path = pair.new
    out: list[Finding] = []
    if 'api' not in skip:
        old_api: dict[str, object] = manifest(interpreter, old_target, names)
        new_api: dict[str, object] = manifest(interpreter, new_target, names)
        out.extend(
            compat_rules.diff_manifests(f'api {version}', old_api, new_api)
        )
    if 'tests' not in skip:
        if tests is None:
            out.append(
                Finding(
                    'skip',
                    f'tests {version}',
                    SUITE,
                    'the old source has no tests',
                )
            )
        else:
            out.extend(
                test_findings(
                    interpreter,
                    tests,
                    old_target,
                    new_target,
                    f'tests {version}',
                )
            )
    if 'typing' not in skip:
        out.extend(compat_typing.typing_findings(pair, names, typed_use, work))
    return out


def griffe_findings(
    checkout: pathlib.Path, tag: str, names: list[str], known: list[Finding]
) -> list[Finding]:
    """Static API breakages from griffe that the runtime check did not already report."""  # noqa: E501
    if not tag_exists(checkout, tag):
        return [
            Finding('skip', 'griffe', tag, 'tag not in the local repository')
        ]
    # griffe maps the search path into its worktree of the old tag, which only
    # works for a path relative to the checkout. An absolute one loads the
    # working tree twice and reports nothing.
    search: str = 'src' if (checkout / 'src').is_dir() else '.'
    seen: set[str] = {
        f.subject.removesuffix('()')
        for f in known
        if f.severity in ('break', 'warn')
    }
    out: list[Finding] = []
    for name in names:
        done: subprocess.CompletedProcess[str] = run(
            [
                'uvx',
                '--no-config',
                'griffe',
                'check',
                name,
                '-a',
                tag,
                '-s',
                search,
                '-f',
                'oneline',
                '--no-color',
            ],
            cwd=checkout,
            timeout=600,
        )
        lines: list[str] = [
            line.strip()
            for line in (done.stdout + done.stderr).splitlines()
            if ': ' in line
        ]
        if done.returncode not in (0, 1) or (
            done.returncode == 1 and not lines
        ):
            out.append(Finding('skip', 'griffe', name, griffe_reason(done)))
            continue
        repeated: int = 0
        for line in lines:
            subject, message = griffe_line(line)
            if subject in seen:
                repeated += 1
            else:
                out.append(Finding('warn', 'griffe', subject, message))
        # Say what griffe found even when every finding repeats the api check,
        # so an empty griffe section never reads as a check that did not run.
        out.append(
            Finding(
                'info',
                'griffe',
                name,
                f'{len(lines)} findings, {repeated} already reported by the api check',  # noqa: E501
            )
        )
    return out


def griffe_reason(done: subprocess.CompletedProcess[str]) -> str:
    """Why a griffe run gave no usable result, which is never an empty text."""
    output: str = done.stderr.strip() or done.stdout.strip()
    tail: str = ' | '.join(output.splitlines()[-2:]) or '(no output)'
    return f'griffe exited with status {done.returncode}: {tail}'


def griffe_line(line: str) -> tuple[str, str]:
    """Split a griffe oneline finding into a dotted object path and its message."""  # noqa: E501
    location, _, rest = line.partition(': ')
    obj, _, message = rest.partition(': ')
    module: str = (
        location.split(':')[0]
        .removesuffix('.py')
        .removesuffix('/__init__')
        .replace('/', '.')
    )
    module = module.removeprefix('src.')
    return (
        f'{module}.{obj.split("(")[0]}',
        f'{obj}: {message}' if '(' in obj else message,
    )


def merge_versions(findings: list[Finding]) -> list[Finding]:
    """One line per finding, with the Python versions it showed up on joined."""  # noqa: E501
    merged: dict[tuple[str, str, str, str], list[str]] = {}
    for finding in findings:
        kind, _, version = finding.source.partition(' ')
        merged.setdefault(
            (finding.severity, kind, finding.subject, finding.message), []
        ).append(version)
    out: list[Finding] = []
    for (severity, kind, subject, message), versions in merged.items():
        label: str = f'{kind} {",".join(v for v in versions if v)}'.strip()
        out.append(Finding(severity, label, subject, message))
    order: dict[str, int] = {
        'break': 0,
        'warn': 1,
        'skip': 2,
        'info': 3,
        'add': 4,
    }
    return sorted(
        out,
        key=lambda f: (
            order.get(f.severity, 9),
            f.source,
            f.subject,
            f.message,
        ),
    )


def check(
    args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
) -> tuple[str, list[Finding]]:
    """Run every check that was not skipped."""
    name: str = project_name(checkout)
    skip: set[str] = set(filter(None, args.skip.split(',')))
    release: Release = resolve_release(args, checkout, name, work)
    new_wheel: pathlib.Path = build_new_wheel(checkout, work)
    names: list[str] = sorted(
        set(top_level_names(release.wheel)) | set(top_level_names(new_wheel))
    )
    findings: list[Finding] = []
    for gone in sorted(
        set(top_level_names(release.wheel)) - set(top_level_names(new_wheel))
    ):
        findings.append(  # noqa: PERF401
            Finding(
                'break',
                'metadata',
                gone,
                'top-level package no longer installed',
            )
        )
    if 'metadata' not in skip:
        findings.extend(
            compat_rules.diff_metadata(
                wheel_metadata(release.wheel), wheel_metadata(new_wheel)
            )
        )
    old_names: list[str] = top_level_names(release.wheel)
    tests: pathlib.Path | None = (
        prepare_old_tests(release, names, work)
        if 'tests' not in skip
        else None
    )
    for python in args.python or [None]:
        findings.extend(
            per_python(
                checkout,
                python,
                release,
                new_wheel,
                old_names,
                skip,
                work,
                tests,
                args.typed_use,
            )
        )
    if 'griffe' not in skip:
        findings.extend(
            griffe_findings(checkout, args.tag, old_names, findings)
        )
    return release.origin, merge_versions(findings)


def report(origin: str, findings: list[Finding]) -> None:
    """Print the findings, breaks first."""
    print(f'compatibility of the working tree against {origin}\n')  # noqa: T201
    for finding in findings:
        print(  # noqa: T201
            f'{finding.severity.upper():5} [{finding.source}] {finding.subject}: {finding.message}'  # noqa: E501
        )
    counts: dict[str, int] = {
        s: sum(f.severity == s for f in findings)
        for s in ('break', 'warn', 'add', 'skip')
    }
    print(  # noqa: T201
        f'\n{counts["break"]} breaks, {counts["warn"]} warnings, {counts["add"]} additions, {counts["skip"]} skipped'  # noqa: E501
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog='ppt check-compat', description=__doc__.split('\n\n')[0]
    )
    parser.add_argument(
        '--against',
        required=True,
        help='released version to compare with, e.g. 4.1.0',
    )
    parser.add_argument(
        '--from',
        dest='source',
        choices=('auto', 'pypi', 'tag'),
        default='auto',
        help='where the old release comes from, default: PyPI when it has it, else the tag',  # noqa: E501
    )
    parser.add_argument(
        '--tag',
        help='git tag of the old release, default: v<version> or <version>',
    )
    parser.add_argument(
        '--python',
        action='append',
        help='interpreter version to check on, repeatable',
    )
    parser.add_argument(
        '--skip',
        default='',
        help='comma separated: api,tests,metadata,griffe,typing',
    )
    parser.add_argument(
        '--typed-use',
        type=compat_typing.typed_use_file,
        metavar='FILE',
        help='Python file that uses the package the way the old release '
        'accepted, for the typing check',
    )
    parser.add_argument('--json', help='also write the findings to this file')
    parser.add_argument(
        '--keep',
        action='store_true',
        help='keep the work directory for inspection',
    )
    parser.add_argument(
        '--fail-on-skip',
        action='store_true',
        help='exit with status 1 when a check was skipped, for callers that '
        'treat a check that did not run as a failure',
    )
    parser.add_argument(
        '--fail-on-warn',
        action='store_true',
        help='exit with status 1 on a warning, such as a new deprecation or '
        'a test that fails on the old release as well',
    )
    return parser.parse_args(argv)


def write_json(path: str, findings: list[Finding]) -> bool:
    """Write the findings as JSON, and say on stderr when that fails."""
    text: str = json.dumps([dataclasses.asdict(f) for f in findings], indent=1)
    try:
        pathlib.Path(path).write_text(text + '\n')
    except OSError as error:
        print(f'could not write {path}: {error}', file=sys.stderr)  # noqa: T201
        return False
    return True


def run_checks(args: argparse.Namespace) -> int:
    """Run the checks, report, and return the exit status."""
    checkout: pathlib.Path = pathlib.Path.cwd()
    work: pathlib.Path = pathlib.Path(tempfile.mkdtemp(prefix='check-compat-'))
    try:
        origin, findings = check(args, checkout, work)
    except (SetupError, subprocess.TimeoutExpired, OSError) as error:
        print(f'check could not run: {error}', file=sys.stderr)  # noqa: T201
        return 2
    finally:
        if args.keep:
            # Run from the work directory: from the checkout, the current
            # directory comes before PYTHONPATH and imports the new code.
            print(  # noqa: T201
                f'work directory kept at {work}: old-X.Y and new-X.Y hold the two releases, run either as '  # noqa: E501
                f'cd {work} && PYTHONPATH=old-X.Y venv-*/bin/python -c "..."',
                file=sys.stderr,
            )
        else:
            shutil.rmtree(work, ignore_errors=True)
    report(origin, findings)
    if args.json and not write_json(args.json, findings):
        # The findings are on stdout by now, but the caller that asked for
        # the file would go on with a missing or an old one.
        return 2
    failing: set[str] = {'break'}
    if args.fail_on_skip:
        failing.add('skip')
    if args.fail_on_warn:
        failing.add('warn')
    return 1 if any(f.severity in failing for f in findings) else 0


def main(argv: list[str]) -> int:
    """Run the checks and report.

    Exit 1 on any break, with --fail-on-skip on any skipped check and with
    --fail-on-warn on any warning. Exit 2
    when the check could not run, whatever the reason. An exception that
    nothing expected would otherwise leave as a traceback with status 1,
    which a caller reads as a break.
    """
    args: argparse.Namespace = parse_args(argv)
    try:
        return run_checks(args)
    except Exception as error:  # noqa: BLE001 - the last line of defence
        reason: str = f'{type(error).__name__}: {error}'.removesuffix(': ')
        print(f'check could not run: {reason}', file=sys.stderr)  # noqa: T201
        traceback.print_exc(file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
