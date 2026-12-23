"""The two trees a check compares: the last release and the working tree.

Both ``ppt check-compat`` and ``ppt check-perf`` measure the working tree
against the released artefacts. This module finds the old release on PyPI or
builds it from its tag, builds a wheel of the working tree, and installs each
into its own directory next to a private venv with the dependencies.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import platform
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile

from python_project_tools.toml_compat import tomllib

RELEASE_FILE_KEYS: tuple[str, ...] = ('filename', 'packagetype', 'url')


class SetupError(Exception):
    """The check could not be set up, so no verdict is possible."""


@dataclasses.dataclass
class Release:
    """The old release: its wheel, its source tree, and where both came from."""  # noqa: E501

    wheel: pathlib.Path
    source: pathlib.Path
    origin: str


def run(
    cmd: list[str],
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 900,
) -> subprocess.CompletedProcess[str]:
    """Run a command and capture its output as text.

    Bytes that do not decode are replaced. A test suite or a checker that
    prints them would otherwise raise here, and end the check in a traceback
    whose exit status reads as a verdict.
    """
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        errors='replace',
        timeout=timeout,
    )


def last_lines(output: str, count: int = 5) -> str:
    """The end of a command's output on one line, never an empty text."""
    return ' | '.join(output.strip().splitlines()[-count:]) or '(no output)'


def must(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    """Run a command and raise SetupError when it fails."""
    done: subprocess.CompletedProcess[str] = run(cmd, **kwargs)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    if done.returncode != 0:
        raise SetupError(
            f'{" ".join(cmd[:4])} failed with status {done.returncode}: '
            f'{last_lines(done.stderr.strip() or done.stdout)}'
        )
    return done


def fetch(url: str, dest: pathlib.Path | None = None) -> bytes | None:
    """Download a URL, to a file when dest is given. None on HTTP 404."""
    request: urllib.request.Request = urllib.request.Request(
        url, headers={'User-Agent': 'python-project-tools'}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data: bytes = response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    if dest is not None:
        dest.write_bytes(data)
    return data


def unpack_sdist(archive: pathlib.Path, destination: pathlib.Path) -> None:
    """Extract an sdist, refusing to do so without the safe ``data`` filter."""
    if not hasattr(tarfile, 'data_filter'):
        raise SetupError(
            'ppt needs tarfile.data_filter (Python 3.10.12, '
            '3.11.4 or later) to unpack sdists safely',
        )
    with tarfile.open(archive) as tar:
        tar.extractall(destination, filter='data')


def download(url: str, dest: pathlib.Path) -> None:
    """Download a file that PyPI lists for the release, so it has to be there."""  # noqa: E501
    if fetch(url, dest) is None:
        raise SetupError(
            f'{url} returned HTTP 404, although PyPI lists it for the release'
        )


def release_files(raw: bytes, url: str) -> list[dict[str, str]]:
    """The files of a release, read from the JSON that PyPI answered with."""
    try:
        files: list[dict[str, str]] = [
            {key: entry[key] for key in RELEASE_FILE_KEYS}
            for entry in json.loads(raw)['urls']
        ]
    except (ValueError, KeyError, TypeError) as error:
        raise SetupError(f'unexpected answer from {url}: {error!r}') from error
    for entry in files:
        for key, value in entry.items():
            if not isinstance(value, str):
                raise SetupError(
                    f'unexpected answer from {url}: {key} is {value!r}'
                )
    return files


def old_from_pypi(
    name: str, version: str, work: pathlib.Path
) -> Release | None:
    """The released wheel and sdist from PyPI, or None when PyPI lacks either."""  # noqa: E501
    url: str = f'https://pypi.org/pypi/{name}/{version}/json'
    raw: bytes | None = fetch(url)
    if raw is None:
        return None
    files: list[dict[str, str]] = release_files(raw, url)
    wheels: list[dict[str, str]] = [
        f for f in files if f['filename'].endswith('-none-any.whl')
    ]
    sdists: list[dict[str, str]] = [
        f for f in files if f['packagetype'] == 'sdist'
    ]
    if not wheels or not sdists:
        return None
    dist: pathlib.Path = work / 'old-dist'
    dist.mkdir()
    wheel: pathlib.Path = dist / wheels[0]['filename']
    download(wheels[0]['url'], wheel)
    archive: pathlib.Path = dist / sdists[0]['filename']
    download(sdists[0]['url'], archive)
    unpacked: pathlib.Path = work / 'old-sdist'
    unpack_sdist(archive, unpacked)
    roots: list[pathlib.Path] = [p for p in unpacked.iterdir() if p.is_dir()]
    return Release(
        wheel,
        roots[0] if len(roots) == 1 else unpacked,
        f'PyPI {name}=={version}',
    )


def old_from_tag(
    tag: str, checkout: pathlib.Path, work: pathlib.Path
) -> Release:
    """Build the old wheel from the release tag, and use the tag's tree as its source."""  # noqa: E501
    source: pathlib.Path = work / 'old-tree'
    source.mkdir()
    archive: subprocess.CompletedProcess[bytes] = subprocess.run(
        ['git', 'archive', '--format=tar', tag],
        cwd=checkout,
        capture_output=True,
    )
    if archive.returncode != 0:
        raise SetupError(
            f'git archive {tag} failed with status {archive.returncode}: '
            f'{last_lines(archive.stderr.decode(errors="replace"))}'
        )
    unpacked: subprocess.CompletedProcess[bytes] = subprocess.run(
        ['tar', '-x', '-C', str(source)],
        input=archive.stdout,
        capture_output=True,
    )
    if unpacked.returncode != 0:
        raise SetupError(
            f'unpacking the archive of {tag} with tar failed with status '
            f'{unpacked.returncode}: '
            f'{last_lines(unpacked.stderr.decode(errors="replace"))}'
        )
    dist: pathlib.Path = work / 'old-dist'
    must(['uv', 'build', '--wheel', '--out-dir', str(dist), str(source)])
    return Release(built_wheel(dist), source, f'tag {tag}, built locally')


def built_wheel(dist: pathlib.Path) -> pathlib.Path:
    """The wheel that a build wrote to dist."""
    wheels: list[pathlib.Path] = sorted(dist.glob('*.whl'))
    if not wheels:
        raise SetupError(f'the build succeeded but left no wheel in {dist}')
    return wheels[0]


def build_new_wheel(
    checkout: pathlib.Path, work: pathlib.Path
) -> pathlib.Path:
    """Build a wheel from the working tree, uncommitted changes included."""
    dist: pathlib.Path = work / 'new-dist'
    must(['uv', 'build', '--wheel', '--out-dir', str(dist)], cwd=checkout)
    return built_wheel(dist)


def top_level_names(wheel: pathlib.Path) -> list[str]:
    """Public top-level packages and modules a wheel installs."""
    names: set[str] = set()
    with zipfile.ZipFile(wheel) as archive:
        for entry in archive.namelist():
            first: str = entry.split('/')[0]
            if first.endswith(('.dist-info', '.data')) or first.startswith(
                '_'
            ):
                continue
            if '/' in entry and entry.endswith('.py'):
                names.add(first)
            elif entry.endswith('.py'):
                names.add(first[:-3])
    return sorted(names)


def project_name(checkout: pathlib.Path) -> str:
    """The distribution name the checkout's pyproject.toml declares."""
    pyproject: pathlib.Path = checkout / 'pyproject.toml'
    try:
        name: object = tomllib.loads(pyproject.read_text(encoding='utf-8'))[
            'project'
        ]['name']
    except (KeyError, TypeError, ValueError) as error:
        # ValueError covers both a file that is not TOML and one that is not
        # UTF-8.
        raise SetupError(
            f'{pyproject} has no usable [project] name: {error!r}'
        ) from error
    if not isinstance(name, str) or not name:
        raise SetupError(f'{pyproject} has no usable [project] name: {name!r}')
    return name


def venv_dir(python: str | None, work: pathlib.Path) -> pathlib.Path:
    """Where the private venv of one ``--python`` value lives."""
    return work / f'venv-{python or "default"}'


def sync_env(
    checkout: pathlib.Path, python: str | None, work: pathlib.Path
) -> pathlib.Path:
    """A private venv with the project's locked dependencies but not the project itself."""  # noqa: E501
    venv: pathlib.Path = venv_dir(python, work)
    env: dict[str, str] = {**os.environ, 'UV_PROJECT_ENVIRONMENT': str(venv)}
    pin: list[str] = ['--python', python] if python else []
    if (checkout / 'uv.lock').exists():
        must(
            [
                'uv',
                'sync',
                '--frozen',
                '--all-groups',
                '--all-extras',
                '--no-install-project',
                '--quiet',
                *pin,
            ],
            cwd=checkout,
            env=env,
        )
    else:
        must(['uv', 'venv', '--quiet', *pin, str(venv)], cwd=work)
    return venv / 'bin' / 'python'


def install(
    python: pathlib.Path, wheel: pathlib.Path, target: pathlib.Path
) -> None:
    """Install one wheel, without dependencies, into its own directory."""
    must(
        [
            'uv',
            'pip',
            'install',
            '--quiet',
            '--no-deps',
            '--no-config',
            '--python',
            str(python),
            '--target',
            str(target),
            str(wheel),
        ],
        cwd=target.parent,
    )


def ensure_deps(
    python: pathlib.Path, wheel: pathlib.Path, checkout: pathlib.Path
) -> None:
    """Without a lock file, install the wheel's own dependencies and pytest into the venv."""  # noqa: E501
    if (checkout / 'uv.lock').exists():
        return
    must(
        [
            'uv',
            'pip',
            'install',
            '--quiet',
            '--python',
            str(python),
            str(wheel),
            'pytest',
        ],
        cwd=wheel.parent,
    )
    must(
        [
            'uv',
            'pip',
            'uninstall',
            '--quiet',
            '--python',
            str(python),
            wheel.name.split('-')[0],
        ],
        cwd=wheel.parent,
    )


def site_dirs(python: pathlib.Path) -> list[pathlib.Path]:
    """The site-packages directories of the venv this interpreter lives in."""  # noqa: E501
    venv: pathlib.Path = python.parent.parent
    return sorted(
        [
            *venv.glob('lib/python*/site-packages'),
            *venv.glob('Lib/site-packages'),
        ]
    )


def tag_exists(checkout: pathlib.Path, tag: str) -> bool:
    """True when the tag is known to the local repository."""
    return (
        run(
            ['git', 'rev-parse', '-q', '--verify', f'refs/tags/{tag}'],
            cwd=checkout,
        ).returncode
        == 0
    )


def resolve_release(
    args: argparse.Namespace,
    checkout: pathlib.Path,
    name: str,
    work: pathlib.Path,
) -> Release:
    """The old release, from PyPI or the tag as asked."""
    tag: str = args.tag or (
        f'v{args.against}'
        if tag_exists(checkout, f'v{args.against}')
        else args.against
    )
    args.tag = tag
    if args.source in ('auto', 'pypi'):
        release: Release | None = old_from_pypi(name, args.against, work)
        if release is not None:
            return release
        if args.source == 'pypi':
            raise SetupError(
                f'{name}=={args.against} has no pure wheel and sdist on PyPI'
            )
    if not tag_exists(checkout, tag):
        raise SetupError(f'no tag {tag} to build the old release from')
    return old_from_tag(tag, checkout, work)


@dataclasses.dataclass
class Pair:
    """The old and the new tree installed for one interpreter."""

    python: pathlib.Path
    version: str
    old: pathlib.Path
    new: pathlib.Path


def interpreter_version(interpreter: pathlib.Path) -> str:
    """The major.minor version of an interpreter, as it reports it itself."""
    done: subprocess.CompletedProcess[str] = run(
        [
            str(interpreter),
            '-c',
            'import sys; print("%d.%d" % sys.version_info[:2])',
        ]
    )
    version: str = done.stdout.strip()
    if done.returncode != 0 or not version:
        # The version names the two trees and labels every finding, so a
        # probe that failed must not go on with an empty one.
        raise SetupError(
            f'{interpreter} did not report its version, status '
            f'{done.returncode}: {last_lines(done.stderr)}'
        )
    return version


@dataclasses.dataclass(frozen=True)
class Build:
    """Which build an interpreter is, as it reports it itself."""

    implementation: str
    version: str
    system: str
    machine: str
    free_threaded: bool
    path: pathlib.Path


# Runs inside the interpreter under test, so the standard library only and
# nothing newer than Python 3.9. The path is the real file, because the
# python of a venv is a link and the venv of a check is removed afterwards.
BUILD_PROBE: str = """
import json, os, platform, sys, sysconfig
print(json.dumps({
    'implementation': sys.implementation.name,
    'version': platform.python_version(),
    'system': sys.platform,
    'machine': platform.machine(),
    'free_threaded': bool(sysconfig.get_config_var('Py_GIL_DISABLED')),
    'path': os.path.realpath(sys.executable),
}))
"""
BUILD_TEXTS: tuple[str, ...] = (
    'implementation',
    'version',
    'system',
    'machine',
    'path',
)


def build_of(answer: object) -> Build | None:
    """The build in what the probe printed, None when it is not all there."""
    if not isinstance(answer, dict):
        return None
    texts: list[object] = [answer.get(key) for key in BUILD_TEXTS]
    free_threaded: object = answer.get('free_threaded')
    if not all(isinstance(text, str) and text for text in texts):
        return None
    if not isinstance(free_threaded, bool):
        return None
    return Build(
        str(answer['implementation']),
        str(answer['version']),
        str(answer['system']),
        str(answer['machine']),
        free_threaded,
        pathlib.Path(str(answer['path'])),
    )


def interpreter_build(interpreter: pathlib.Path) -> Build:
    """Ask an interpreter which build it is.

    uv picks the interpreter for a version, and only the interpreter knows
    what it turned out to be: a build for another architecture and a
    free-threaded build both answer to ``--python 3.14``.
    """
    done: subprocess.CompletedProcess[str] = run(
        [str(interpreter), '-I', '-S', '-c', BUILD_PROBE]
    )
    try:
        answer: object = json.loads(done.stdout)
    except ValueError:
        answer = None
    build: Build | None = build_of(answer) if done.returncode == 0 else None
    if build is None:
        raise SetupError(
            f'{interpreter} did not report its build, status '
            f'{done.returncode}: {last_lines(done.stderr or done.stdout)}'
        )
    return build


def machine_architecture(system: str = sys.platform) -> str:
    """The architecture of the machine itself, as a native build names it."""
    # On macOS the process is not asked first: a ppt that runs translated
    # under Rosetta reports x86_64 on a machine that is arm64, and would
    # then take the translated interpreters for the native ones. macOS
    # answers 1 to this name on Apple silicon whatever the process is. An
    # Intel Mac does not know the name or answers 0, and no process runs
    # translated there, so its own architecture is the machine's. That one
    # is read with platform.machine(), because Windows has no os.uname().
    if system == 'darwin':
        done: subprocess.CompletedProcess[str] = run(
            ['/usr/sbin/sysctl', '-n', 'hw.optional.arm64']
        )
        if done.returncode == 0 and done.stdout.strip() == '1':
            return 'arm64'
    return platform.machine()


def install_pair(
    checkout: pathlib.Path,
    python: str | None,
    release: Release,
    new_wheel: pathlib.Path,
    work: pathlib.Path,
) -> Pair:
    """Install both wheels for one interpreter, each into its own directory."""
    if venv_dir(python, work).exists():
        raise SetupError(
            f'--python {python} is given twice: name every version once'
        )
    interpreter: pathlib.Path = sync_env(checkout, python, work)
    ensure_deps(interpreter, new_wheel, checkout)
    version: str = interpreter_version(interpreter)
    old_target: pathlib.Path = work / f'old-{version}'
    new_target: pathlib.Path = work / f'new-{version}'
    if old_target.exists() or new_target.exists():
        # The trees are named after the version, so a second value for the
        # same one would install over the first.
        raise SetupError(
            f'--python {python} resolves to Python {version}, the same minor '
            'version as an earlier --python value: name every version once'
        )
    for wheel, target in (
        (release.wheel, old_target),
        (new_wheel, new_target),
    ):
        target.mkdir()
        install(interpreter, wheel, target)
    return Pair(interpreter, version, old_target, new_target)
