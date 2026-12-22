"""Tests for the set-up that check-compat and check-perf share.

Nothing here needs uv or the network: every command and download is faked,
because the tests are about what a failure of one is turned into.

Run with ``uv run pytest tests/test_release_trees.py``.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

from python_project_tools import release_trees
from python_project_tools.release_trees import Pair, Release, SetupError

JSON_URL: str = 'https://pypi.org/pypi/spamlib/1.0/json'
WHEEL_URL: str = 'https://files.example/spamlib-1.0-py3-none-any.whl'
SDIST_URL: str = 'https://files.example/spamlib-1.0.tar.gz'
ANSWER: dict[str, object] = {
    'urls': [
        {
            'filename': 'spamlib-1.0-py3-none-any.whl',
            'packagetype': 'bdist_wheel',
            'url': WHEEL_URL,
        },
        {
            'filename': 'spamlib-1.0.tar.gz',
            'packagetype': 'sdist',
            'url': SDIST_URL,
        },
    ]
}


def test_run_replaces_bytes_that_do_not_decode() -> None:
    """A tool that prints such bytes must not end the check in a traceback."""
    done: subprocess.CompletedProcess[str] = release_trees.run(
        [
            sys.executable,
            '-c',
            'import sys\n'
            "sys.stdout.buffer.write(b'spam \\xff eggs')\n"
            "sys.stderr.buffer.write(b'ham \\xfe bacon')\n",
        ]
    )
    assert done.returncode == 0
    assert done.stdout.startswith('spam ')
    assert done.stdout.endswith(' eggs')
    assert done.stderr.startswith('ham ')
    assert done.stderr.endswith(' bacon')


@pytest.mark.parametrize(
    ('stdout', 'stderr', 'expected'),
    [
        ('', 'spam\neggs\n', 'spam | eggs'),
        ('ham\n', '', 'ham'),
        ('', '', '(no output)'),
    ],
)
def test_must_names_the_status_and_never_ends_on_a_bare_colon(
    stdout: str,
    stderr: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 3, stdout=stdout, stderr=stderr
        )

    monkeypatch.setattr(release_trees, 'run', fake_run)
    with pytest.raises(SetupError) as raised:
        release_trees.must(['uv', 'build'])
    assert str(raised.value) == f'uv build failed with status 3: {expected}'


def no_build(cmd: list[str], **kwargs: object) -> None:
    """Stand-in for must: the build 'succeeds' and leaves nothing behind."""


def test_build_new_wheel_without_a_wheel_is_a_setup_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(release_trees, 'must', no_build)
    with pytest.raises(SetupError, match=r'left no wheel in .*new-dist'):
        release_trees.build_new_wheel(tmp_path, tmp_path)


def test_build_new_wheel_returns_the_wheel(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel: pathlib.Path = tmp_path / 'new-dist/spamlib-1.1-py3-none-any.whl'
    wheel.parent.mkdir()
    wheel.write_bytes(b'')
    monkeypatch.setattr(release_trees, 'must', no_build)
    assert release_trees.build_new_wheel(tmp_path, tmp_path) == wheel


def fake_git_and_tar(
    monkeypatch: pytest.MonkeyPatch, tar_status: int, tar_stderr: bytes
) -> None:
    """Let git archive succeed and tar end as given."""

    def fake_subprocess_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        if cmd[0] == 'git':
            return subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b'')
        return subprocess.CompletedProcess(
            cmd, tar_status, stdout=b'', stderr=tar_stderr
        )

    monkeypatch.setattr(release_trees.subprocess, 'run', fake_subprocess_run)


@pytest.mark.parametrize(
    ('stderr', 'expected'),
    [
        (b'tar: spam \xff\ntar: Error exit\n', 'tar: Error exit'),
        (b'', r'\(no output\)'),
    ],
)
def test_old_from_tag_with_a_failing_tar_is_a_setup_error(
    stderr: bytes,
    expected: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_git_and_tar(monkeypatch, 2, stderr)
    with pytest.raises(
        SetupError, match=f'v1.0 with tar failed with status 2: .*{expected}'
    ):
        release_trees.old_from_tag('v1.0', tmp_path, tmp_path)


def test_old_from_tag_without_a_wheel_is_a_setup_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_git_and_tar(monkeypatch, 0, b'')
    monkeypatch.setattr(release_trees, 'must', no_build)
    with pytest.raises(SetupError, match=r'left no wheel in .*old-dist'):
        release_trees.old_from_tag('v1.0', tmp_path, tmp_path)


def fake_fetch(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, bytes | None]
) -> list[str]:
    """Answer every download from a table, and return the list of URLs asked."""  # noqa: E501
    asked: list[str] = []

    def fetch(url: str, dest: pathlib.Path | None = None) -> bytes | None:
        asked.append(url)
        data: bytes | None = answers[url]
        if data is not None and dest is not None:
            dest.write_bytes(data)
        return data

    monkeypatch.setattr(release_trees, 'fetch', fetch)
    return asked


def test_old_from_pypi_without_the_release_is_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one 404 that is an answer: PyPI does not have this version."""
    fake_fetch(monkeypatch, {JSON_URL: None})
    assert release_trees.old_from_pypi('spamlib', '1.0', tmp_path) is None


@pytest.mark.parametrize(
    'raw',
    [
        b'not json',
        b'\xff',
        b'{}',
        b'[]',
        b'{"urls": null}',
        b'{"urls": ["spam"]}',
        b'{"urls": [{"filename": "spamlib-1.0.tar.gz", "url": "u"}]}',
        b'{"urls": [{"packagetype": "sdist", "url": "u"}]}',
        b'{"urls": [{"filename": "spamlib-1.0.tar.gz", '
        b'"packagetype": "sdist"}]}',
        b'{"urls": [{"filename": 1, "packagetype": "sdist", "url": "u"}]}',
    ],
)
def test_old_from_pypi_with_an_unexpected_answer_is_a_setup_error(
    raw: bytes, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_fetch(monkeypatch, {JSON_URL: raw})
    with pytest.raises(SetupError, match=f'unexpected answer from {JSON_URL}'):
        release_trees.old_from_pypi('spamlib', '1.0', tmp_path)


@pytest.mark.parametrize('missing', [WHEEL_URL, SDIST_URL])
def test_old_from_pypi_names_the_file_that_was_not_there(
    missing: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers: dict[str, bytes | None] = {
        JSON_URL: json.dumps(ANSWER).encode(),
        WHEEL_URL: b'wheel',
        SDIST_URL: b'sdist',
    }
    answers[missing] = None
    fake_fetch(monkeypatch, answers)
    with pytest.raises(SetupError) as raised:
        release_trees.old_from_pypi('spamlib', '1.0', tmp_path)
    assert missing in str(raised.value)
    assert '404' in str(raised.value)


def test_old_from_pypi_downloads_and_unpacks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = fake_fetch(
        monkeypatch,
        {
            JSON_URL: json.dumps(ANSWER).encode(),
            WHEEL_URL: b'wheel',
            SDIST_URL: b'sdist',
        },
    )

    def unpack(archive: pathlib.Path, destination: pathlib.Path) -> None:
        (destination / 'spamlib-1.0').mkdir(parents=True)

    monkeypatch.setattr(release_trees, 'unpack_sdist', unpack)
    release: Release | None = release_trees.old_from_pypi(
        'spamlib', '1.0', tmp_path
    )
    assert release == Release(
        tmp_path / 'old-dist/spamlib-1.0-py3-none-any.whl',
        tmp_path / 'old-sdist/spamlib-1.0',
        'PyPI spamlib==1.0',
    )
    assert asked == [JSON_URL, WHEEL_URL, SDIST_URL]
    assert release.wheel.read_bytes() == b'wheel'


def fake_installs(
    monkeypatch: pytest.MonkeyPatch,
    versions: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    """Replace uv with directories, and the version probe with a table.

    The table is keyed on the ``--python`` value, which is the tail of the
    venv directory the interpreter lives in.
    """

    def sync_env(
        checkout: pathlib.Path, python: str | None, work: pathlib.Path
    ) -> pathlib.Path:
        venv: pathlib.Path = work / f'venv-{python or "default"}'
        (venv / 'bin').mkdir(parents=True)
        return venv / 'bin' / 'python'

    def ensure_deps(
        python: pathlib.Path, wheel: pathlib.Path, checkout: pathlib.Path
    ) -> None:
        return None

    def install(
        python: pathlib.Path, wheel: pathlib.Path, target: pathlib.Path
    ) -> None:
        return None

    def run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        venv: str = pathlib.Path(cmd[0]).parent.parent.name
        return versions[venv.removeprefix('venv-')]

    monkeypatch.setattr(release_trees, 'sync_env', sync_env)
    monkeypatch.setattr(release_trees, 'ensure_deps', ensure_deps)
    monkeypatch.setattr(release_trees, 'install', install)
    monkeypatch.setattr(release_trees, 'run', run)


def probe(
    stdout: str, returncode: int = 0, stderr: str = ''
) -> subprocess.CompletedProcess[str]:
    """What the version probe of one interpreter answers."""
    return subprocess.CompletedProcess(
        [], returncode, stdout=stdout, stderr=stderr
    )


def pair_for(python: str | None, work: pathlib.Path) -> Pair:
    """Install a made-up release for one ``--python`` value."""
    wheel: pathlib.Path = work / 'spamlib-1.0-py3-none-any.whl'
    return release_trees.install_pair(
        work, python, Release(wheel, work, 'a test'), wheel, work
    )


def test_install_pair_names_both_trees_after_the_version(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_installs(monkeypatch, {'3.12': probe('3.12\n')})
    assert pair_for('3.12', tmp_path) == Pair(
        tmp_path / 'venv-3.12/bin/python',
        '3.12',
        tmp_path / 'old-3.12',
        tmp_path / 'new-3.12',
    )
    assert (tmp_path / 'old-3.12').is_dir()
    assert (tmp_path / 'new-3.12').is_dir()


@pytest.mark.parametrize(
    ('answer', 'expected'),
    [
        (probe('', 1, 'spam\nno such interpreter\n'), 'no such interpreter'),
        (probe('3.12\n', 1), r'status 1.*\(no output\)'),
        (probe('\n'), r'status 0.*\(no output\)'),
    ],
)
def test_install_pair_refuses_a_version_probe_that_failed(
    answer: subprocess.CompletedProcess[str],
    expected: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_installs(monkeypatch, {'default': answer})
    with pytest.raises(SetupError, match=expected) as raised:
        pair_for(None, tmp_path)
    assert 'did not report its version' in str(raised.value)
    # An empty version used to give directories named 'old-' and 'new-'.
    assert not (tmp_path / 'old-').exists()


def test_install_pair_refuses_two_values_for_the_same_minor_version(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_installs(
        monkeypatch, {'3.12': probe('3.12\n'), '3.12.7': probe('3.12\n')}
    )
    pair_for('3.12', tmp_path)
    with pytest.raises(SetupError) as raised:
        pair_for('3.12.7', tmp_path)
    assert str(raised.value) == (
        '--python 3.12.7 resolves to Python 3.12, the same minor version as '
        'an earlier --python value: name every version once'
    )


def test_install_pair_refuses_the_same_value_twice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_installs(monkeypatch, {'3.12': probe('3.12\n')})
    pair_for('3.12', tmp_path)
    with pytest.raises(SetupError) as raised:
        pair_for('3.12', tmp_path)
    assert str(raised.value) == (
        '--python 3.12 is given twice: name every version once'
    )


@pytest.mark.parametrize(
    'text',
    [
        '',
        '[project]\n',
        '[project]\nname = 3\n',
        '[project]\nname = ""\n',
        'project = "spam"\n',
        'not toml [\n',
    ],
)
def test_project_name_that_cannot_be_read_is_a_setup_error(
    text: str, tmp_path: pathlib.Path
) -> None:
    (tmp_path / 'pyproject.toml').write_text(text)
    with pytest.raises(SetupError, match=r'pyproject\.toml has no usable'):
        release_trees.project_name(tmp_path)


def test_project_name_in_bytes_that_do_not_decode_is_a_setup_error(
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / 'pyproject.toml').write_bytes(b'[project]\nname = "\xff"\n')
    with pytest.raises(SetupError, match=r'pyproject\.toml has no usable'):
        release_trees.project_name(tmp_path)


def test_project_name(tmp_path: pathlib.Path) -> None:
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "spamlib"\n')
    assert release_trees.project_name(tmp_path) == 'spamlib'
