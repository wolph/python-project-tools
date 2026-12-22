"""Tests for the compatibility rules and the API manifest.

Run with ``uv run pytest tests/test_compat.py``.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tarfile
import textwrap
import typing

import pytest

from python_project_tools import api_manifest, check_compat, compat_rules

OLD_SOURCE: str = """
import enum
import json
from typing import Union

__all__ = ['convert', 'Spam', 'Colour', 'Number', 'helper', 'gone']

Number = Union[int, float]


def convert(value, default=0, *, strict=False, **options):
    return value


def helper(a, b, /, c=1, *args):
    return a


def gone():
    return None


class Base:
    pass


class Spam(Base):
    def __init__(self, eggs, ham=None):
        self.eggs = eggs

    def fry(self, minutes=3):
        return minutes

    def boil(self):
        return 1

    @property
    def size(self):
        return 1

    def __len__(self):
        return 1


class Colour(enum.Enum):
    RED = 1
    GREEN = 2
"""

NEW_SOURCE: str = """
import enum
import typing as _typing

__all__ = ['convert', 'Spam', 'Colour', 'Number', 'helper', 'shiny']

Number = _typing.Union[int, float, complex]


def convert(value, fallback=0, *, strict=True):
    return value


def helper(x, y, /, c=1, *args):
    return x


def shiny():
    return None


class Spam:
    def __init__(self, eggs, ham):
        self.eggs = eggs

    def fry(self, minutes, oil=True):
        return minutes

    @property
    def boil(self):
        return 1

    @property
    def size(self):
        return 1


class Colour(enum.Enum):
    RED = 1
"""


def make_package(root: pathlib.Path, source: str) -> pathlib.Path:
    """Write a one-module package named spamlib under root."""
    package: pathlib.Path = root / 'spamlib'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(textwrap.dedent(source))
    (package / 'extra.py').write_text('def tool():\n    return 1\n')
    return root


def manifest_of(root: pathlib.Path) -> dict[str, object]:
    """Run api_manifest.py on a package tree, the way check_compat does."""
    done: subprocess.CompletedProcess[str] = subprocess.run(
        [
            sys.executable,
            '-I',
            '-S',
            api_manifest.__file__,
            '--path',
            str(root),
            '--package',
            'spamlib',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.fixture(scope='module')
def findings(
    tmp_path_factory: pytest.TempPathFactory,
) -> list[compat_rules.Finding]:
    """Findings between the old and the new spamlib, with extra.py removed from the new one."""  # noqa: E501
    old: pathlib.Path = make_package(
        tmp_path_factory.mktemp('old'), OLD_SOURCE
    )
    new: pathlib.Path = make_package(
        tmp_path_factory.mktemp('new'), NEW_SOURCE
    )
    (new / 'spamlib' / 'extra.py').unlink()
    return compat_rules.diff_manifests(
        'api', manifest_of(old), manifest_of(new)
    )


def lines(findings: list[compat_rules.Finding], severity: str) -> set[str]:
    """Findings of one severity as 'subject: message' strings."""
    return {
        f'{f.subject}: {f.message}' for f in findings if f.severity == severity
    }


@pytest.mark.parametrize(
    'expected',
    [
        'spamlib.convert: `default` can no longer be passed by keyword (removed or renamed)',  # noqa: E501
        'spamlib.convert: `**options` removed',
        'spamlib.gone: removed',
        'spamlib.Base: removed',
        'spamlib.Spam: no longer a subclass of spamlib.Base',
        'spamlib.Spam(): `ham` lost its default and is now required',
        'spamlib.Spam.fry: `minutes` lost its default and is now required',
        'spamlib.Spam.boil: changed from method to property',
        'spamlib.Spam.__len__: member removed',
        'spamlib.Colour.GREEN: enum member removed',
        'spamlib.extra: module removed',
    ],
)
def test_breaks(findings: list[compat_rules.Finding], expected: str) -> None:
    assert expected in lines(findings, 'break')


@pytest.mark.parametrize(
    'expected',
    [
        'spamlib.convert: default of `strict` changed from False to True',
        'spamlib.helper: positional-only parameter 1 renamed from `a` to `x`',
        'spamlib.Number: type alias changed from ',
        'spamlib.Union: re-export of ',
        'spamlib.json: module alias for json removed',
    ],
)
def test_warnings(findings: list[compat_rules.Finding], expected: str) -> None:
    # The reprs of typing objects differ between Python versions, so the
    # alias lines are matched on their stable prefix.
    assert any(line.startswith(expected) for line in lines(findings, 'warn'))


def test_enum_member_reported_once(
    findings: list[compat_rules.Finding],
) -> None:
    assert [
        f.message for f in findings if f.subject == 'spamlib.Colour.GREEN'
    ] == ['enum member removed']


def test_additions(findings: list[compat_rules.Finding]) -> None:
    assert {
        'spamlib.shiny: new public name',
        'spamlib.Spam.fry: new optional parameter `oil`',
    } <= lines(findings, 'add')


def test_nothing_else_breaks(findings: list[compat_rules.Finding]) -> None:
    """Positional-only renames, aliases and re-exports never count as breaks."""  # noqa: E501
    assert not any(
        'helper' in line or 'Number' in line or 'json' in line
        for line in lines(findings, 'break')
    )


def test_identical_trees_have_no_findings(tmp_path: pathlib.Path) -> None:
    root: pathlib.Path = make_package(tmp_path, OLD_SOURCE)
    assert (
        compat_rules.diff_manifests(
            'api', manifest_of(root), manifest_of(root)
        )
        == []
    )


def signature(*params: tuple[str, str, bool]) -> dict[str, object]:
    """A described signature from (name, kind, has_default) triples."""
    return {
        'params': [
            {
                'name': n,
                'kind': k,
                'has_default': d,
                'default': '0' if d else None,
            }
            for n, k, d in params
        ],
        'returns': None,
    }


def test_keyword_only_move_is_a_break() -> None:
    old: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False),
        ('b', 'POSITIONAL_OR_KEYWORD', True),
    )
    new: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False), ('b', 'KEYWORD_ONLY', True)
    )
    found: list[compat_rules.Finding] = compat_rules.diff_signature(
        'api', 'f', old, new
    )
    assert [f.message for f in found if f.severity == 'break'] == [
        '`b` is now keyword-only'
    ]


def test_inserted_parameter_moves_the_next_one() -> None:
    old: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False),
        ('b', 'POSITIONAL_OR_KEYWORD', True),
    )
    new: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False),
        ('x', 'POSITIONAL_OR_KEYWORD', True),
        ('b', 'POSITIONAL_OR_KEYWORD', True),
    )
    found: list[compat_rules.Finding] = compat_rules.diff_signature(
        'api', 'f', old, new
    )
    assert [f.message for f in found if f.severity == 'break'] == [
        '`b` moved from position 2 to 3'
    ]


def test_rename_in_place_only_breaks_keywords() -> None:
    old: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False),
        ('b', 'POSITIONAL_OR_KEYWORD', True),
    )
    new: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False),
        ('c', 'POSITIONAL_OR_KEYWORD', True),
    )
    found: list[compat_rules.Finding] = compat_rules.diff_signature(
        'api', 'f', old, new
    )
    assert [f.message for f in found if f.severity == 'break'] == [
        '`b` can no longer be passed by keyword (removed or renamed)'
    ]


def test_new_required_parameter_is_a_break() -> None:
    old: dict[str, object] = signature(('a', 'POSITIONAL_OR_KEYWORD', False))
    new: dict[str, object] = signature(
        ('a', 'POSITIONAL_OR_KEYWORD', False), ('b', 'KEYWORD_ONLY', False)
    )
    found: list[compat_rules.Finding] = compat_rules.diff_signature(
        'api', 'f', old, new
    )
    assert [f.message for f in found] == ['new required parameter `b`']


def test_kwargs_absorbs_a_removed_keyword() -> None:
    old: dict[str, object] = signature(('a', 'KEYWORD_ONLY', True))
    new: dict[str, object] = signature(('kwargs', 'VAR_KEYWORD', False))
    assert compat_rules.diff_signature('api', 'f', old, new) == []


def metadata(
    python: str | None,
    deps: list[str],
    extras: list[str] | None = None,
    points: dict[str, dict[str, str]] | None = None,
) -> dict[str, object]:
    """Wheel metadata in the shape check_compat reads it."""
    return {
        'requires_python': python,
        'requires_dist': deps,
        'extras': extras or [],
        'entry_points': points or {},
    }


def test_metadata_rules() -> None:
    old: dict[str, object] = metadata(
        '>=3.9',
        ['eggs>=1.0', 'ham', 'toast>=2; extra == "fast"'],
        ['fast', 'slow'],
        {'console_scripts': {'spam': 'spamlib:main', 'fry': 'spamlib:fry'}},
    )
    new: dict[str, object] = metadata(
        '>=3.11',
        ['eggs>=1.4', 'ham<3', 'bacon', 'toast>=2; extra == "fast"'],
        ['fast'],
        {'console_scripts': {'spam': 'spamlib.cli:main'}},
    )
    found: set[str] = {
        f'{f.severity} {f.subject}: {f.message}'
        for f in compat_rules.diff_metadata(old, new)
    }
    assert found == {
        'break Requires-Python: drops Python 3.9, 3.10 (>=3.9 -> >=3.11)',
        'break eggs: minimum raised from 1.0 to 1.4',
        'warn ham: now capped: <3',
        'warn bacon: new required dependency: bacon',
        'break extra slow: extra removed',
        'break console_scripts:fry: entry point removed',
        'warn console_scripts:spam: now points to spamlib.cli:main, was spamlib:main',  # noqa: E501
    }


def test_griffe_line() -> None:
    from python_project_tools import check_compat

    assert check_compat.griffe_line(
        'src/spamlib/core.py:12: convert(default): Parameter was removed'
    ) == ('spamlib.core.convert', 'convert(default): Parameter was removed')
    assert check_compat.griffe_line(
        'spamlib/__init__.py:3: KT: Attribute value was changed: a -> b'
    ) == ('spamlib.KT', 'Attribute value was changed: a -> b')


def test_check_compat_is_registered() -> None:
    from python_project_tools import check_compat, cli

    assert cli.COMMANDS['check-compat'] is check_compat.main


def test_unpack_sdist_refuses_without_data_filter(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload: pathlib.Path = tmp_path / 'spam.txt'
    payload.write_text('eggs')
    archive: pathlib.Path = tmp_path / 'spam.tar'
    with tarfile.open(archive, 'w') as tar:
        tar.add(payload, arcname='spam.txt')
    monkeypatch.delattr(tarfile, 'data_filter', raising=False)
    with pytest.raises(check_compat.SetupError, match='data_filter'):
        check_compat.unpack_sdist(archive, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_manifest_runs_isolated_without_site_packages(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[list[str]] = []

    def fake_must(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{}', stderr='')

    monkeypatch.setattr(check_compat, 'must', fake_must)
    site: pathlib.Path = tmp_path / 'venv/lib/python3.13/site-packages'
    site.mkdir(parents=True)
    python: pathlib.Path = tmp_path / 'venv/bin/python'
    result: dict[str, object] = check_compat.manifest(
        python, tmp_path, ['spamlib']
    )
    assert result == {}
    argv: list[str] = captured[0]
    assert '-I' in argv
    assert '-S' in argv
    assert api_manifest.__file__ in argv
    # -S hides the venv, so its site-packages is handed over by name.
    assert argv[argv.index('--site') + 1] == str(site)


def test_site_dirs_finds_posix_and_windows_layouts(
    tmp_path: pathlib.Path,
) -> None:
    posix: pathlib.Path = tmp_path / 'posix/lib/python3.10/site-packages'
    posix.mkdir(parents=True)
    windows: pathlib.Path = tmp_path / 'windows/Lib/site-packages'
    windows.mkdir(parents=True)
    assert check_compat.site_dirs(tmp_path / 'posix/bin/python') == [posix]
    assert check_compat.site_dirs(tmp_path / 'windows/Scripts/python.exe') == [
        windows
    ]
    assert check_compat.site_dirs(tmp_path / 'missing/bin/python') == []


def run_manifest_with_dependency(
    tmp_path: pathlib.Path, with_site: bool
) -> subprocess.CompletedProcess[str]:
    """Run api_manifest.py on a package that imports eggs from another directory."""  # noqa: E501
    root: pathlib.Path = make_package(
        tmp_path / 'root', 'import eggs\n\nSPAM = eggs.EGGS\n'
    )
    site: pathlib.Path = tmp_path / 'site'
    site.mkdir()
    (site / 'eggs.py').write_text('EGGS = 3\n')
    # A .pth file is what -S keeps from running.
    (site / 'ham.pth').write_text('import sys; sys.exit(13)\n')
    extra: list[str] = ['--site', str(site)] if with_site else []
    return subprocess.run(
        [
            sys.executable,
            '-I',
            '-S',
            api_manifest.__file__,
            '--path',
            str(root),
            *extra,
            '--package',
            'spamlib',
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_manifest_imports_a_dependency_from_a_site_dir(
    tmp_path: pathlib.Path,
) -> None:
    done: subprocess.CompletedProcess[str] = run_manifest_with_dependency(
        tmp_path, with_site=True
    )
    assert done.returncode == 0, done.stderr
    modules: dict[str, object] = json.loads(done.stdout)['modules']
    assert 'spamlib' in modules
    assert 'eggs' not in modules


def test_manifest_without_the_site_dir_cannot_import_the_dependency(
    tmp_path: pathlib.Path,
) -> None:
    done: subprocess.CompletedProcess[str] = run_manifest_with_dependency(
        tmp_path, with_site=False
    )
    assert done.returncode != 0
    assert "No module named 'eggs'" in done.stderr


def test_run_suite_reports_stderr_when_stdout_is_empty(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        cmd: list[str],
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 900,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 4, stdout='', stderr="ERROR: usage\nNo module named 'spam'\n"
        )

    def fake_args(python: pathlib.Path, tests: pathlib.Path) -> list[str]:
        return ['-m', 'pytest']

    monkeypatch.setattr(check_compat, 'run', fake_run)
    monkeypatch.setattr(check_compat, 'pytest_args', fake_args)
    status, failed, tail = check_compat.run_suite(
        tmp_path / 'python', tmp_path, tmp_path
    )
    assert status == 4
    assert failed == set()
    assert "No module named 'spam'" in tail


@pytest.mark.parametrize(
    ('flags', 'severity', 'expected'),
    [
        ([], 'skip', 0),
        (['--fail-on-skip'], 'skip', 1),
        (['--fail-on-skip'], 'info', 0),
        (['--fail-on-skip'], 'break', 1),
        (['--fail-on-skip'], 'warn', 0),
        ([], 'warn', 0),
        (['--fail-on-warn'], 'warn', 1),
        (['--fail-on-warn'], 'skip', 0),
        (['--fail-on-warn'], 'info', 0),
        (['--fail-on-warn'], 'add', 0),
        (['--fail-on-warn', '--fail-on-skip'], 'skip', 1),
        (['--fail-on-warn', '--fail-on-skip'], 'warn', 1),
    ],
)
def test_fail_on_skip_and_fail_on_warn_decide_the_exit_status(
    flags: list[str],
    severity: str,
    expected: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_check(
        args: object, checkout: pathlib.Path, work: pathlib.Path
    ) -> tuple[str, list[compat_rules.Finding]]:
        return 'spam 1.0', [
            compat_rules.Finding(severity, 'tests 3.13', 'old test suite', 'x')
        ]

    monkeypatch.setattr(check_compat, 'check', fake_check)
    assert check_compat.main(['--against', '1.0', *flags]) == expected


SuiteResult: typing.TypeAlias = tuple[int, set[str], str]


def script_suite(
    monkeypatch: pytest.MonkeyPatch, results: dict[str, SuiteResult]
) -> None:
    """Make run_suite answer with a fixed result per target directory."""

    def fake_suite(
        python: pathlib.Path,
        tests: pathlib.Path,
        target: pathlib.Path,
        nodes: list[str] | None = None,
    ) -> SuiteResult:
        return results[target.name]

    monkeypatch.setattr(check_compat, 'run_suite', fake_suite)


def suite_findings(tmp_path: pathlib.Path) -> list[compat_rules.Finding]:
    """The findings of test_findings for the scripted old and new trees."""
    return check_compat.test_findings(
        tmp_path / 'python',
        tmp_path / 'tests',
        tmp_path / 'old',
        tmp_path / 'new',
        'tests 3.13',
    )


def test_run_suite_reads_the_failures_of_a_suite_that_asks_for_colour(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A coloured summary starts with an escape code, not with FAILED."""
    tests: pathlib.Path = tmp_path / 'suite'
    tests.mkdir()
    (tests / 'pytest.ini').write_text('[pytest]\naddopts = --color=yes\n')
    (tests / 'test_spam.py').write_text('def test_eggs():\n    assert 0\n')
    monkeypatch.setenv('FORCE_COLOR', '1')
    monkeypatch.setenv('PY_COLORS', '1')
    monkeypatch.delenv('NO_COLOR', raising=False)
    status, failed, tail = check_compat.run_suite(
        pathlib.Path(sys.executable), tests, tmp_path
    )
    assert status == 1
    assert failed == {'test_spam.py::test_eggs'}
    assert '\x1b' not in tail


def test_run_suite_turns_colour_off(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(
        cmd: list[str],
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 900,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, env))
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    monkeypatch.setattr(check_compat, 'run', fake_run)
    monkeypatch.setenv('FORCE_COLOR', '1')
    monkeypatch.setenv('PY_COLORS', '1')
    status, failed, tail = check_compat.run_suite(
        tmp_path / 'python', tmp_path, tmp_path
    )
    cmd, env = calls[-1]
    assert '--color=no' in cmd
    assert env is not None
    assert env['NO_COLOR'] == '1'
    assert 'FORCE_COLOR' not in env
    assert 'PY_COLORS' not in env
    # A reason built from this tail must not end on a bare colon.
    assert (status, failed, tail) == (0, set(), '(no output)')


@pytest.mark.parametrize('new_status', [1, -11, 137])
@pytest.mark.parametrize('old_status', [0, 1, 2, 5, -11])
def test_a_failure_without_a_readable_test_is_never_an_empty_list(
    new_status: int,
    old_status: int,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script_suite(
        monkeypatch,
        {
            'new': (new_status, set(), 'Fatal Python error'),
            'old': (old_status, set(), '3 passed'),
        },
    )
    found: list[compat_rules.Finding] = suite_findings(tmp_path)
    assert [f.severity for f in found] == [
        'break' if old_status == 0 else 'skip'
    ]
    assert found[0].source == 'tests 3.13'
    assert found[0].subject == 'old test suite'


def test_an_unreadable_failure_is_a_break_when_the_old_release_passes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_suite(
        monkeypatch,
        {
            'new': (-11, set(), 'Fatal Python error: Segmentation fault'),
            'old': (0, set(), '3 passed'),
        },
    )
    assert [f.message for f in suite_findings(tmp_path)] == [
        'exits with status -11 on the new code, passes on the old release, '
        'no failing test could be read: '
        'Fatal Python error: Segmentation fault'
    ]


def test_an_unreadable_failure_on_both_sides_is_a_skip_with_the_tail(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_suite(
        monkeypatch,
        {
            'new': (1, set(), 'spam | 1 failed'),
            'old': (1, set(), 'eggs | 1 failed'),
        },
    )
    assert [f.message for f in suite_findings(tmp_path)] == [
        'exits with status 1 on the new code and with status 1 on the old '
        'release, no failing test could be read: spam | 1 failed'
    ]


@pytest.mark.parametrize(
    ('tail', 'expected'),
    [
        ('.. [100%] | 2 passed in 0.03s', '2 passed'),
        (
            's. | 1 passed, 1 skipped in 62.50s (0:01:02)',
            '1 passed, 1 skipped',
        ),
        ('3 skipped in 0.01s', '3 skipped'),
        # What pytest prints when the project's addopts cancel our -q.
        ('PASSED [100%] | ===== 2 passed in 0.03s =====', '2 passed'),
        ('(no output)', '(no output)'),
    ],
)
def test_a_suite_that_passes_says_what_ran(
    tail: str,
    expected: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a line, a suite that passed looks like one that never ran."""
    script_suite(monkeypatch, {'new': (0, set(), tail)})
    assert suite_findings(tmp_path) == [
        compat_rules.Finding(
            'info',
            'tests 3.13',
            'old test suite',
            f'passes on the new code: {expected}',
        )
    ]


def test_readable_failures_still_go_through_the_rerun(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_suite(
        monkeypatch,
        {
            'new': (1, {'t.py::test_spam', 't.py::test_eggs'}, '2 failed'),
            'old': (1, {'t.py::test_eggs'}, '1 failed'),
        },
    )
    assert {
        (f.severity, f.subject, f.message) for f in suite_findings(tmp_path)
    } == {
        (
            'break',
            't.py::test_spam',
            'passes on the old release, fails on the new code (3 of 3 runs)',
        ),
        ('warn', 't.py::test_eggs', 'fails on the old release as well'),
    }


def griffe_skip(
    done: subprocess.CompletedProcess[str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> list[compat_rules.Finding]:
    """The griffe findings for one package when griffe ends as given."""

    def fake_run(
        cmd: list[str],
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 900,
    ) -> subprocess.CompletedProcess[str]:
        return done

    def fake_tag_exists(checkout: pathlib.Path, tag: str) -> bool:
        return True

    monkeypatch.setattr(check_compat, 'run', fake_run)
    monkeypatch.setattr(check_compat, 'tag_exists', fake_tag_exists)
    return check_compat.griffe_findings(tmp_path, 'v1.0', ['spamlib'], [])


@pytest.mark.parametrize(
    ('status', 'stdout', 'stderr', 'expected'),
    [
        (2, '', '', 'griffe exited with status 2: (no output)'),
        (1, '', '', 'griffe exited with status 1: (no output)'),
        (2, 'spam\neggs\n', '', 'griffe exited with status 2: spam | eggs'),
        (
            -9,
            'spam\n',
            'ham\nbacon\n',
            'griffe exited with status -9: ham | bacon',
        ),
    ],
)
def test_griffe_skip_always_gives_a_reason(
    status: int,
    stdout: str,
    stderr: str,
    expected: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
        ['uvx'], status, stdout=stdout, stderr=stderr
    )
    assert griffe_skip(done, tmp_path, monkeypatch) == [
        compat_rules.Finding('skip', 'griffe', 'spamlib', expected)
    ]


def one_finding(
    args: object, checkout: pathlib.Path, work: pathlib.Path
) -> tuple[str, list[compat_rules.Finding]]:
    """Stand-in for check that found one break."""
    return 'spam 1.0', [
        compat_rules.Finding('break', 'api 3.13', 'spamlib.gone', 'removed')
    ]


def test_check_without_a_project_name_is_a_setup_error(
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / 'pyproject.toml').write_text('[tool.spam]\neggs = 1\n')
    args: argparse.Namespace = check_compat.parse_args(['--against', '1.0'])
    with pytest.raises(check_compat.SetupError, match=r'\[project\] name'):
        check_compat.check(args, tmp_path, tmp_path)


def test_main_without_a_project_name_is_exit_status_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / 'pyproject.toml').write_text('[tool.spam]\neggs = 1\n')
    monkeypatch.chdir(tmp_path)
    assert check_compat.main(['--against', '1.0']) == 2
    error: str = capsys.readouterr().err
    assert error.startswith('check could not run: ')
    assert '[project] name' in error
    assert 'Traceback' not in error


def test_main_writes_the_findings_as_json(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_compat, 'check', one_finding)
    target: pathlib.Path = tmp_path / 'findings.json'
    assert check_compat.main(['--against', '1.0', '--json', str(target)]) == 1
    assert json.loads(target.read_text()) == [
        {
            'severity': 'break',
            'source': 'api 3.13',
            'subject': 'spamlib.gone',
            'message': 'removed',
        }
    ]


def test_main_that_cannot_write_the_json_is_exit_status_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A traceback here would be status 1, which a caller reads as a break."""
    monkeypatch.setattr(check_compat, 'check', one_finding)
    # A directory cannot be written to as a file.
    assert (
        check_compat.main(['--against', '1.0', '--json', str(tmp_path)]) == 2
    )
    out, err = capsys.readouterr()
    # The findings were printed before the write was tried.
    assert 'BREAK [api 3.13] spamlib.gone: removed' in out
    assert err.startswith(f'could not write {tmp_path}: ')
    assert 'Traceback' not in err


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (RuntimeError('spam went off'), 'RuntimeError: spam went off'),
        (KeyError('eggs'), "KeyError: 'eggs'"),
        (StopIteration(), 'StopIteration'),
    ],
)
def test_main_turns_an_unexpected_error_into_exit_status_2(
    error: Exception,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Status 1 is a verdict, and a crash of the check is not one."""

    def broken_check(
        args: object, checkout: pathlib.Path, work: pathlib.Path
    ) -> tuple[str, list[compat_rules.Finding]]:
        raise error

    monkeypatch.setattr(check_compat, 'check', broken_check)
    assert check_compat.main(['--against', '1.0']) == 2
    captured: str = capsys.readouterr().err
    assert captured.startswith(f'check could not run: {expected}')
    assert 'Traceback (most recent call last)' in captured
    assert 'broken_check' in captured


def test_main_catches_an_unexpected_error_while_reporting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken_report(origin: str, findings: object) -> None:
        raise RuntimeError('spam went off')

    monkeypatch.setattr(check_compat, 'check', one_finding)
    monkeypatch.setattr(check_compat, 'report', broken_report)
    assert check_compat.main(['--against', '1.0']) == 2
    assert 'check could not run: RuntimeError: spam went off' in (
        capsys.readouterr().err
    )


def test_main_leaves_an_interrupt_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(
        args: object, checkout: pathlib.Path, work: pathlib.Path
    ) -> tuple[str, list[compat_rules.Finding]]:
        raise KeyboardInterrupt

    monkeypatch.setattr(check_compat, 'check', interrupted)
    with pytest.raises(KeyboardInterrupt):
        check_compat.main(['--against', '1.0'])


def script_suite_runs(
    monkeypatch: pytest.MonkeyPatch, runs: dict[str, list[SuiteResult]]
) -> None:
    """Make run_suite answer with the next result of its target directory."""

    def fake_suite(
        python: pathlib.Path,
        tests: pathlib.Path,
        target: pathlib.Path,
        nodes: list[str] | None = None,
    ) -> SuiteResult:
        return runs[target.name].pop(0)

    monkeypatch.setattr(check_compat, 'run_suite', fake_suite)


def test_a_rerun_that_cannot_run_is_not_a_flaky_test(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node id that pytest does not find again must not end as a warning."""
    node: str = 't.py::test_spam[a'
    lost: SuiteResult = (4, set(), f'ERROR: not found: {node}')
    script_suite_runs(
        monkeypatch,
        {
            'new': [(1, {node}, '1 failed'), lost, lost],
            'old': [(0, set(), '1 passed'), lost, lost],
        },
    )
    assert suite_findings(tmp_path) == [
        compat_rules.Finding(
            'skip',
            'tests 3.13',
            node,
            'failed on the new code, but the rerun that tells a break from '
            'a flaky test exits with status 4 on the new code and with '
            'status 4 on the old release, no failing test could be read: '
            f'ERROR: not found: {node}',
        )
    ]


def test_a_rerun_that_crashes_on_the_new_code_only_is_a_break(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node: str = 't.py::test_spam'
    script_suite_runs(
        monkeypatch,
        {
            'new': [(1, {node}, '1 failed'), (-11, set(), 'Fatal error')],
            'old': [(0, set(), '1 passed'), (0, set(), '1 passed')],
        },
    )
    assert suite_findings(tmp_path) == [
        compat_rules.Finding(
            'break',
            'tests 3.13',
            node,
            'failed on the new code, and its rerun exits with status -11 on '
            'the new code, passes on the old release, no failing test could '
            'be read: Fatal error',
        )
    ]


def test_a_test_that_passes_its_reruns_is_still_flaky(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node: str = 't.py::test_spam'
    passed: SuiteResult = (0, set(), '1 passed')
    script_suite_runs(
        monkeypatch,
        {
            'new': [(1, {node}, '1 failed'), passed, passed],
            'old': [passed, passed, passed],
        },
    )
    assert [(f.severity, f.message) for f in suite_findings(tmp_path)] == [
        (
            'warn',
            'flaky: failed 1 of 3 runs on the new code, 0 of 3 on the old '
            'release',
        )
    ]
