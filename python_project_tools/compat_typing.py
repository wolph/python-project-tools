"""Check that code typed against the last release still type checks.

A typing break is a call written the way the last release accepted that a
type checker now rejects, while nothing changed at runtime. The caller hands
over a file that uses the package the old way, and each of five type checkers
checks that file twice: with the old tree on its search path and with the new
one. A diagnostic that only the new tree gets is a break. What both trees get
cancels out, so the package does not have to be clean. The comparison is
keyed on checker, line, rule and message, and it counts how often each tree
reports a diagnostic, never how many diagnostics a tree has in total.

Every checker runs through ``uvx``, in a fresh directory per tree, so the
checkout cannot shadow the tree. Next to the copy of the typed-use file goes a
control file with an import that cannot resolve, an import of every package
under test and one plain type error. A run only counts when the checker
reports the first and the last and stays silent about the packages. That is
what tells a clean result from a checker that left the files out, ignored its
search path or reads a configuration that silences it.

The control file vouches for the checker, not for the file next to it: a
checker can give up on the typed-use file and still check the control file
as always. So the copy that the checker sees ends in one more line, a
planted type error, and a run only counts when the checker reports an error
on exactly that line. The line is in the copy alone, never in the file of
the caller, and in no finding and no count.

A comment that tells a checker what to ignore or how to check
(``# type: ignore``, ``# pyright: basic``) switches a rule off on both trees,
which hides the break the check is for, and the planted error cannot see
that: in basic mode pyright still reports the planted error and no longer
reports an incompatible override. A typed-use file may need such a comment
as a last resort, so it skips only the checkers that read it, before they
start, and the others run and report as usual. ``STEERING`` says which
checker reads which comment.
"""

from __future__ import annotations

import argparse
import ast
import collections
import collections.abc
import concurrent.futures
import dataclasses
import io
import json
import os
import pathlib
import re
import subprocess
import tokenize
import urllib.parse
import urllib.request
from typing import TypeVar

from python_project_tools.compat_rules import Finding
from python_project_tools.release_trees import Pair, run, site_dirs

T = TypeVar('T')

TYPED_USE: str = 'typed_use.py'
CONTROL: str = 'ppt_control.py'
MISSING: str = 'ppt_no_such_module'
# Which comment steers which checker. A checker reads a comment when the
# comment can change what it reports, on one line or for the whole file,
# which happens on both trees, so a break under it is never seen. Measured
# on 2026-12-22 with mypy 2.5.0, pyright 1.1.414, basedpyright 1.40.2,
# ty 1.5.0 and pyrefly 1.5.3: every row below was run in each of the five,
# behind the line of an error, on the line above it and as the first line
# of the file. A shape that was not measured counts as read, because a
# skip that was not needed shows up in the report and a break that went
# unseen does not. pyright also reads a comment that follows another
# comment, hence a search and not a match.
STEERING: tuple[tuple[re.Pattern[str], frozenset[str]], ...] = (
    # The ignore comment of the typing specification. On the first line it
    # silences the whole file for four of them, and pyrefly reads it there
    # as a comment for the line below. With "-errors" behind it, it silences
    # the whole file for pyrefly.
    (
        re.compile(r'#\s*type\s*:\s*ignore\b'),
        frozenset({'mypy', 'pyright', 'basedpyright', 'pyrefly'}),
    ),
    # ty reads the same comment, except with codes of which none names ty:
    # "[assignment]" and "[invalid-assignment]" changed nothing anywhere,
    # "[ty:invalid-assignment]" silenced the error.
    (
        re.compile(r'#\s*type\s*:\s*ignore\b(?!\[[\w-]+(,\s*[\w-]+)*\])'),
        frozenset({'ty'}),
    ),
    (re.compile(r'#\s*mypy\s*:'), frozenset({'mypy'})),
    (re.compile(r'#\s*pyright\s*:'), frozenset({'pyright', 'basedpyright'})),
    # Neither pyright nor basedpyright read any comment of this name that
    # was tried. It is addressed to basedpyright, so that one counts as
    # reading it.
    (re.compile(r'#\s*basedpyright\s*:'), frozenset({'basedpyright'})),
    (re.compile(r'#\s*pyrefly\s*:'), frozenset({'pyrefly'})),
    (re.compile(r'#\s*ty\s*:'), frozenset({'ty'})),
)
# The last line of the copy that a checker sees. Every checker has to report
# it, which shows that it analysed the typed-use file and did not skip it.
PLANTED: str = 'ppt_planted_error: int = "spam"'
TIMEOUT: int = 600
# What each checker calls its levels, in the three this check tells apart.
SEVERITIES: dict[str, str] = {
    'error': 'error',
    'warning': 'warning',
    'warn': 'warning',
    'information': 'info',
    'info': 'info',
    'note': 'info',
    'none': 'info',
}
# The finding a new diagnostic becomes. Info level is left out: a revealed
# type is not a rejection.
REPORTED: dict[str, str] = {'error': 'break', 'warning': 'warn'}
# The rule a use of something deprecated is filed under: reportDeprecated by
# pyright and basedpyright, deprecated by ty, by pyrefly and by the error
# code that mypy has switched off by default. A deprecation keeps the old
# call working until the next major version, so it is a warning here even
# where a strict checker calls it an error.
DEPRECATION_RULES: frozenset[str] = frozenset(
    {'reportDeprecated', 'deprecated'}
)


class CheckerError(Exception):
    """A checker gave no result that can be trusted, so its check is skipped."""  # noqa: E501


@dataclasses.dataclass(frozen=True, order=True)
class Diagnostic:
    """One line of a checker's verdict, in the same shape for all five."""

    file: str
    line: int
    severity: str
    rule: str
    message: str


@dataclasses.dataclass(frozen=True)
class Tree:
    """One of the two trees, and the directory a checker runs in for it."""

    side: str
    run_dir: pathlib.Path
    target: pathlib.Path
    python: pathlib.Path
    version: str


@dataclasses.dataclass(frozen=True)
class Checker:
    """How to run one type checker and read what it prints."""

    name: str
    config_name: str
    config: collections.abc.Callable[[Tree], str]
    arguments: collections.abc.Callable[[Tree], list[str]]
    parse: collections.abc.Callable[[str], list[Diagnostic]]


def field(item: object, key: str, kind: type[T]) -> T:
    """One member of a JSON object, refused when it is not what the parser was written for."""  # noqa: E501
    value: object = item.get(key) if isinstance(item, dict) else None
    if not isinstance(value, kind):
        raise CheckerError(
            f'no {kind.__name__} named {key!r} in {json.dumps(item)[:120]}'
        )
    return value


def optional(item: object, key: str) -> str:
    """A string member that a checker may leave out, such as the rule of a note."""  # noqa: E501
    if not isinstance(item, dict):
        raise CheckerError(f'no object: {json.dumps(item)[:120]}')
    value: object = item.get(key)
    if value is None:
        return ''
    if not isinstance(value, str):
        raise CheckerError(
            f'no string named {key!r} in {json.dumps(item)[:120]}'
        )
    return value


def loaded(text: str) -> object:
    """Parse JSON, with a CheckerError that shows what was there instead."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise CheckerError(f'not JSON: {text.strip()[:120]}') from error


def severity_of(raw: str) -> str:
    """A checker's level as error, warning or info."""
    if raw not in SEVERITIES:
        raise CheckerError(f'unknown severity {raw!r}')
    return SEVERITIES[raw]


def one_line(message: str) -> str:
    """A message without its line breaks and indentation."""
    return ' '.join(message.split())


def tail(text: str) -> str:
    """The last three lines a command printed, on one line."""
    lines: list[str] = [
        line.strip() for line in text.splitlines() if line.strip()
    ]
    # A reason that ends on a bare colon reads as a message that was cut off.
    return ' | '.join(lines[-3:]) or '(no output)'


def parse_mypy(output: str) -> list[Diagnostic]:
    """Read ``mypy --output json``: one JSON object per line."""
    out: list[Diagnostic] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        item: object = loaded(line)
        out.append(
            Diagnostic(
                field(item, 'file', str),
                field(item, 'line', int),
                severity_of(field(item, 'severity', str)),
                optional(item, 'code'),
                one_line(field(item, 'message', str)),
            )
        )
    return out


def parse_pyright(output: str) -> list[Diagnostic]:
    """Read ``pyright --outputjson``, which basedpyright prints as well."""
    out: list[Diagnostic] = []
    for item in field(loaded(output), 'generalDiagnostics', list):
        start: dict[str, object] = field(
            field(item, 'range', dict), 'start', dict
        )
        out.append(
            Diagnostic(
                field(item, 'file', str),
                # pyright counts lines from 0.
                field(start, 'line', int) + 1,
                severity_of(field(item, 'severity', str)),
                optional(item, 'rule'),
                one_line(field(item, 'message', str)),
            )
        )
    return out


def sarif_location(result: dict[str, object]) -> tuple[str, int]:
    """The file and line of a SARIF result, ('', 0) for one without a place."""
    locations: list[object] = field(result, 'locations', list)
    if not locations:
        return '', 0
    physical: dict[str, object] = field(locations[0], 'physicalLocation', dict)
    uri: str = field(field(physical, 'artifactLocation', dict), 'uri', str)
    parts: urllib.parse.SplitResult = urllib.parse.urlsplit(uri)
    file: str = (
        urllib.request.url2pathname(parts.path)
        if parts.scheme == 'file'
        else uri
    )
    return file, field(field(physical, 'region', dict), 'startLine', int)


def parse_ty(output: str) -> list[Diagnostic]:
    """Read ``ty check --output-format sarif``."""
    out: list[Diagnostic] = []
    for sarif_run in field(loaded(output), 'runs', list):
        for result in field(sarif_run, 'results', list):
            file, line = sarif_location(result)
            out.append(
                Diagnostic(
                    file,
                    line,
                    severity_of(field(result, 'level', str)),
                    optional(result, 'ruleId'),
                    one_line(
                        field(field(result, 'message', dict), 'text', str)
                    ),
                )
            )
    return out


def parse_pyrefly(output: str) -> list[Diagnostic]:
    """Read ``pyrefly check --output-format json``."""
    out: list[Diagnostic] = []
    for item in field(loaded(output), 'errors', list):
        # The long description lists every directory that was searched.
        message: str = optional(item, 'concise_description') or field(
            item, 'description', str
        )
        out.append(
            Diagnostic(
                field(item, 'path', str),
                field(item, 'line', int),
                severity_of(field(item, 'severity', str)),
                optional(item, 'name'),
                one_line(message),
            )
        )
    return out


def mypy_config(tree: Tree) -> str:
    """An empty configuration, so mypy reads none of the user's own."""
    return '[mypy]\n'


def mypy_arguments(tree: Tree) -> list[str]:
    """Strict mypy. The tree reaches it through MYPYPATH."""
    return [
        '--config-file',
        'mypy.ini',
        '--strict',
        '--python-version',
        tree.version,
        '--python-executable',
        str(tree.python),
        '--no-incremental',
        '--output',
        'json',
        TYPED_USE,
        CONTROL,
    ]


def pyright_config(tree: Tree) -> str:
    """Strict mode and the tree: pyright takes neither on the command line."""
    return (
        json.dumps(
            {
                'include': [TYPED_USE, CONTROL],
                'extraPaths': [str(tree.target)],
                'typeCheckingMode': 'strict',
            },
            indent=1,
        )
        + '\n'
    )


def pyright_arguments(tree: Tree) -> list[str]:
    """The files to check are in the configuration, not on the command line."""
    return [
        '-p',
        'pyrightconfig.json',
        '--pythonpath',
        str(tree.python),
        '--pythonversion',
        tree.version,
        '--outputjson',
    ]


def empty_config(tree: Tree) -> str:
    """No settings: the checker runs with its defaults."""
    return ''


def ty_arguments(tree: Tree) -> list[str]:
    """Run ty with its default rules, away from any project configuration."""
    return [
        'check',
        '--config-file',
        'ty.toml',
        '--python',
        str(tree.python),
        '--extra-search-path',
        str(tree.target),
        '--python-version',
        tree.version,
        '--output-format',
        'sarif',
        '--no-progress',
        '--color',
        'never',
        TYPED_USE,
        CONTROL,
    ]


def pyrefly_arguments(tree: Tree) -> list[str]:
    """Run pyrefly with its default rules, away from any project configuration."""  # noqa: E501
    return [
        'check',
        '--config',
        'pyrefly.toml',
        '--search-path',
        str(tree.target),
        '--python-interpreter-path',
        str(tree.python),
        '--python-version',
        tree.version,
        '--output-format',
        'json',
        '--summary=none',
        '--progress-bar',
        'no',
        '--color',
        'never',
        TYPED_USE,
        CONTROL,
    ]


CHECKERS: tuple[Checker, ...] = (
    Checker('mypy', 'mypy.ini', mypy_config, mypy_arguments, parse_mypy),
    Checker(
        'pyright',
        'pyrightconfig.json',
        pyright_config,
        pyright_arguments,
        parse_pyright,
    ),
    Checker(
        'basedpyright',
        'pyrightconfig.json',
        pyright_config,
        pyright_arguments,
        parse_pyright,
    ),
    Checker('ty', 'ty.toml', empty_config, ty_arguments, parse_ty),
    Checker(
        'pyrefly',
        'pyrefly.toml',
        empty_config,
        pyrefly_arguments,
        parse_pyrefly,
    ),
)


def environment(tree: Tree) -> dict[str, str]:
    """The environment of one checker run.

    MYPYPATH is how mypy takes an extra search path, and it replaces
    whatever the caller had there. ty merges the user's own configuration
    into every run, also with ``--config-file``, so the directory it looks
    in is pointed at an empty one. PYTHONPATH goes, because a checkout on
    it is one more copy of the package for a checker to find.
    """
    env: dict[str, str] = {
        **os.environ,
        'MYPYPATH': str(tree.target),
        'XDG_CONFIG_HOME': str(tree.run_dir / 'xdg-config'),
    }
    env.pop('PYTHONPATH', None)
    return env


def present(target: pathlib.Path, names: list[str]) -> list[str]:
    """The packages and modules under test that a tree really holds."""
    return [
        name
        for name in names
        if name.isidentifier()
        and ((target / name).is_dir() or (target / f'{name}.py').is_file())
    ]


def control_source(names: list[str]) -> str:
    """The control file: line 1 cannot resolve, then one line per package.

    The type error sits two lines below the last import. Every import is
    used on the last line, so that an unused import is not what a strict
    checker has to say about these lines.
    """
    imports: str = ''.join(f'import {name}\n' for name in names)
    used: str = ', '.join([MISSING, *names])
    return (
        f'import {MISSING}\n{imports}\ncontrol: int = "spam"\nprint({used})\n'
    )


def planted_copy(source: bytes) -> tuple[bytes, int]:
    """The typed-use file with the planted error as its last line, and the number of that line.

    The file stays in bytes, so its own encoding declaration keeps its
    meaning. Lines are counted the way Python and the checkers count them:
    ``str.splitlines`` also breaks on a form feed, ``bytes.splitlines`` does
    not.
    """  # noqa: E501
    body: bytes = source
    if body and not body.endswith((b'\n', b'\r')):
        body += b'\n'
    return body + PLANTED.encode() + b'\n', len(body.splitlines()) + 1


def unresolved_rule(
    diagnostics: list[Diagnostic], names: list[str], side: str
) -> str:
    """The rule of an import that cannot resolve, once the control file vouches for the run.

    The rule is taken from the checker's own output, because the checkers
    rename these rules between releases.
    """  # noqa: E501
    control: dict[int, list[Diagnostic]] = {}
    for diagnostic in diagnostics:
        if diagnostic.file == CONTROL:
            control.setdefault(diagnostic.line, []).append(diagnostic)
    if not any(d.severity == 'error' for d in control.get(len(names) + 3, [])):
        raise CheckerError(
            f'did not report the control error on the {side} tree, so '
            'nothing shows that it checked the files'
        )
    unresolved: set[str] = {
        d.rule for d in control.get(1, []) if d.severity == 'error'
    }
    if len(unresolved) != 1:
        raise CheckerError(
            f'gave the unresolvable control import {len(unresolved)} rules '
            f'on the {side} tree, so an unresolved package would go unnoticed'
        )
    for index, name in enumerate(names):
        for diagnostic in control.get(index + 2, []):
            raise CheckerError(
                f'cannot resolve {name} on the {side} tree: '
                f'{diagnostic.message}'
            )
    return unresolved.pop()


def proven(
    diagnostics: list[Diagnostic], names: list[str], side: str, planted: int
) -> list[Diagnostic]:
    """The diagnostics of the typed-use file, once the run has shown that it can be trusted.

    The control file shows that the checker works and finds the tree, the
    planted error on the last line shows that it analysed the typed-use
    file. Everything on the planted line is left out of the result.

    An import that the old tree cannot resolve leaves its names without a
    type, which hides every error, so the old run does not count. The new
    tree is checked after the old one: an import that cannot resolve there
    resolved on the old tree, and the control imports show that the checker
    finds the new tree. The module is gone, which is a diagnostic like any
    other.
    """  # noqa: E501
    unresolved: str = unresolved_rule(diagnostics, names, side)
    typed: list[Diagnostic] = [d for d in diagnostics if d.file == TYPED_USE]
    if not any(d.line == planted and d.severity == 'error' for d in typed):
        raise CheckerError(
            f'did not report the error that was planted on line {planted} '
            f'of the typed-use copy on the {side} tree, so nothing shows '
            'that it analysed the file (a file that ends in a call that '
            'never returns does this)'
        )
    kept: list[Diagnostic] = [d for d in typed if d.line != planted]
    if side == 'old':
        for diagnostic in kept:
            if diagnostic.rule == unresolved:
                raise CheckerError(
                    'unresolved import in the typed-use file on the old '
                    f'tree, line {diagnostic.line}: {diagnostic.message}'
                )
    return kept


def local_name(file: str, run_dir: pathlib.Path) -> str:
    """A file as a path relative to the run directory when it lives there."""
    path: pathlib.Path = pathlib.Path(file)
    if not path.is_absolute():
        # A checker prints relative paths from the directory it ran in.
        path = run_dir / path
    try:
        return path.resolve().relative_to(run_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def normalise(diagnostic: Diagnostic, tree: Tree) -> Diagnostic:
    """Take out what differs between the two runs without being a difference.

    The run directory and the tree are in the file names and in some
    messages. Both spellings of a path go, because a checker may print the
    resolved one while the work directory is known through a symbolic link.
    """
    message: str = diagnostic.message
    spellings: list[tuple[str, str]] = [
        (str(spelling), name)
        for path, name in (
            (tree.run_dir, '<work>'),
            (tree.target, '<package>'),
        )
        for spelling in (path, path.resolve())
    ]
    # The longest first: one spelling can be the end of the other.
    for spelling, name in sorted(spellings, key=lambda pair: -len(pair[0])):
        message = message.replace(spelling, name)
    return dataclasses.replace(
        diagnostic,
        file=local_name(diagnostic.file, tree.run_dir),
        message=one_line(message),
    )


def launch(
    cmd: list[str],
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run uvx. A hang or a missing uvx skips one checker instead of stopping the whole check."""  # noqa: E501
    try:
        return run(cmd, cwd=cwd, env=env, timeout=TIMEOUT)
    except subprocess.TimeoutExpired as error:
        raise CheckerError(f'timed out after {TIMEOUT} seconds') from error
    except OSError as error:
        raise CheckerError(f'cannot be run: {error}') from error


def checker_version(name: str, cwd: pathlib.Path | None = None) -> str:
    """Fetch a checker and return its version.

    Both trees are then checked with exactly this version, so a release
    that lands between the two runs cannot look like a break.
    """
    done: subprocess.CompletedProcess[str] = launch(
        ['uvx', '--no-config', name, '--version'], cwd=cwd
    )
    if done.returncode != 0:
        raise CheckerError(
            f'cannot be fetched: {tail(done.stderr or done.stdout)}'
        )
    found: re.Match[str] | None = re.search(
        rf'^{re.escape(name)} (\d\S*)', done.stdout, re.MULTILINE
    )
    if found is None:
        raise CheckerError(
            f'cannot tell its version from: {tail(done.stdout)}'
        )
    return found.group(1)


def prepare(
    checker: Checker, tree: Tree, typed_use: pathlib.Path, names: list[str]
) -> int:
    """Fill a fresh run directory: the copy, the control file, the configuration.

    Returns the line of the copy that holds the planted error.
    """  # noqa: E501
    copy, planted = planted_copy(typed_use.read_bytes())
    tree.run_dir.mkdir(parents=True)
    (tree.run_dir / 'xdg-config').mkdir()
    (tree.run_dir / TYPED_USE).write_bytes(copy)
    (tree.run_dir / CONTROL).write_text(control_source(names))
    (tree.run_dir / checker.config_name).write_text(checker.config(tree))
    return planted


def run_checker(
    checker: Checker,
    version: str,
    tree: Tree,
    typed_use: pathlib.Path,
    names: list[str],
) -> list[Diagnostic]:
    """Check the typed-use file against one tree and return its proven diagnostics."""  # noqa: E501
    held: list[str] = present(tree.target, names)
    planted: int = prepare(checker, tree, typed_use, held)
    done: subprocess.CompletedProcess[str] = launch(
        [
            'uvx',
            '--no-config',
            f'{checker.name}@{version}',
            *checker.arguments(tree),
        ],
        cwd=tree.run_dir,
        env=environment(tree),
    )
    # All five exit with 1 when they report an error. Anything above that is
    # a crash or a command line they refuse.
    if done.returncode not in (0, 1):
        raise CheckerError(
            f'exit status {done.returncode} on the {tree.side} tree: '
            f'{tail(done.stderr or done.stdout)}'
        )
    try:
        raw: list[Diagnostic] = checker.parse(done.stdout)
    except CheckerError as error:
        raise CheckerError(
            f'output on the {tree.side} tree cannot be read: {error}'
        ) from error
    return proven([normalise(d, tree) for d in raw], held, tree.side, planted)


def finding_severity(diagnostic: Diagnostic) -> str:
    """What a new diagnostic is to a user: a break, or a warning."""
    if diagnostic.rule in DEPRECATION_RULES:
        return 'warn'
    return REPORTED[diagnostic.severity]


def reported(diagnostics: list[Diagnostic]) -> collections.Counter[Diagnostic]:
    """How often a tree reports each diagnostic that can become a finding."""
    return collections.Counter(
        d for d in diagnostics if d.severity in REPORTED
    )


def counted_message(message: str, old: int, new: int) -> str:
    """A message, with the two counts when the new tree reports it more than once.

    The findings of one check are merged on their text further on, so two
    findings that read the same would come out as one line. The count is
    in the message for that reason.
    """  # noqa: E501
    if new == 1:
        return message
    return f'{message} ({new} times on the new tree, {old} on the old tree)'


def compare(
    checker: str,
    version: str,
    label: str,
    file_name: str,
    old: list[Diagnostic],
    new: list[Diagnostic],
) -> list[Finding]:
    """Turn the diagnostics of the two trees into findings.

    Two diagnostics are the same when line, level, rule and message agree,
    and each tree is asked how often it reports one. A checker that prints
    a diagnostic twice on both trees cancels out. One that the new tree
    reports more often than the old tree did is a finding: a second error
    on a line can read exactly like the first.
    """
    before: collections.Counter[Diagnostic] = reported(old)
    after: collections.Counter[Diagnostic] = reported(new)
    out: list[Finding] = [
        Finding(
            finding_severity(d),
            label,
            f'{checker} {file_name}:{d.line} [{d.rule}]',
            counted_message(d.message, before[d], after[d]),
        )
        for d in sorted(after - before)
    ]
    gone: int = (before - after).total()
    if gone:
        out.append(
            Finding(
                'info',
                label,
                checker,
                f'{gone} of the old diagnostics not reported on the new tree',
            )
        )
    # Always say what each tree had, so an empty result never reads as a
    # check that did not run.
    out.append(
        Finding(
            'info',
            label,
            checker,
            f'diagnostics: {before.total()} on the old tree, '
            f'{after.total()} on the new tree ({checker} {version})',
        )
    )
    return out


def checker_findings(
    checker: Checker,
    pair: Pair,
    names: list[str],
    typed_use: pathlib.Path,
    work: pathlib.Path,
) -> list[Finding]:
    """The findings of one checker on one interpreter, or the reason it was skipped."""  # noqa: E501
    label: str = f'typing {pair.version}'
    base: pathlib.Path = work / f'typing-{pair.version}' / checker.name
    try:
        base.mkdir(parents=True)
        version: str = checker_version(checker.name, base)
        # The old tree first: proven() lets an unresolved import of the new
        # tree through because the old run has already passed.
        old: list[Diagnostic] = run_checker(
            checker,
            version,
            Tree('old', base / 'old', pair.old, pair.python, pair.version),
            typed_use,
            names,
        )
        new: list[Diagnostic] = run_checker(
            checker,
            version,
            Tree('new', base / 'new', pair.new, pair.python, pair.version),
            typed_use,
            names,
        )
    except CheckerError as error:
        return [Finding('skip', label, checker.name, str(error))]
    except (OSError, ValueError) as error:
        # A directory that cannot be made, a file that cannot be read,
        # output that cannot be decoded: one checker has no result, which
        # is no reason to lose the findings of the other four.
        reason: str = f'could not run: {type(error).__name__}: {error}'
        return [Finding('skip', label, checker.name, reason)]
    return compare(checker.name, version, label, typed_use.name, old, new)


def tree_findings(pair: Pair, names: list[str]) -> list[Finding]:
    """A skip when one of the trees holds nothing to check against.

    A checker that does not find the package in the tree takes any copy
    the venv holds, and would compare that copy with itself.
    """
    for side, target in (('old', pair.old), ('new', pair.new)):
        if not present(target, names):
            return [
                Finding(
                    'skip',
                    f'typing {pair.version}',
                    'typed use',
                    f'the {side} tree holds none of {", ".join(names)}',
                )
            ]
    return []


def venv_findings(pair: Pair, names: list[str]) -> list[Finding]:
    """A skip when the venv has the package too, through a dependency.

    All five checkers search the tree before the venv, which the tests
    prove with a decoy, for the versions of the day the tests ran. Nothing
    in a run can prove it again for the version that was fetched today, so
    the result is not one to pass a release on. The checkers still run, and
    their findings are reported next to this one.
    """
    copies: list[str] = sorted(
        {
            name
            for site in site_dirs(pair.python)
            for name in present(site, names)
        }
    )
    if not copies:
        return []
    return [
        Finding(
            'skip',
            f'typing {pair.version}',
            'typed use',
            f'the venv holds its own copy of {", ".join(copies)}, so the '
            'result relies on every checker searching the tree first',
        )
    ]


def imports_package(source: str | bytes, names: list[str]) -> bool:
    """True when the source imports one of the top-level names, absolutely."""
    wanted: set[str] = set(names)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(alias.name.split('.')[0] in wanted for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            module: str = node.module or ''
            if node.level == 0 and module.split('.')[0] in wanted:
                return True
    return False


def readers(comment: str) -> frozenset[str]:
    """The checkers that read a comment, none for one that steers no checker."""  # noqa: E501
    found: set[str] = set()
    for pattern, names in STEERING:
        if pattern.search(comment):
            found |= names
    return frozenset(found)


def steering_comments(source: bytes) -> list[tuple[int, str]]:
    """The line and the text of every comment that steers a type checker.

    Only real comment tokens count, so the same text inside a string
    literal is left alone.
    """
    return [
        (token.start[0], token.string)
        for token in tokenize.tokenize(io.BytesIO(source).readline)
        if token.type == tokenize.COMMENT and readers(token.string)
    ]


def inspected(
    typed_use: pathlib.Path, names: list[str]
) -> tuple[str, list[tuple[int, str]]]:
    """Why a typed-use file can say nothing about the package, '' when it can, and its steering comments.

    A file that never imports the package is clean on both trees whatever
    changed between them, so it would read as a typing check that passed.
    The comments are for later: each one skips the checkers that read it.
    """  # noqa: E501
    name: str = typed_use.name
    try:
        # In bytes, so that Python reads the encoding the file declares.
        source: bytes = typed_use.read_bytes()
    except OSError as error:
        return f'{name} could not be read: {error}', []
    try:
        used: bool = imports_package(source, names)
        steering: list[tuple[int, str]] = steering_comments(source)
    except (SyntaxError, ValueError, tokenize.TokenError) as error:
        return f'{name} is not valid Python: {error}', []
    if not used:
        return (
            f'{name} imports none of {", ".join(names)}, so it checks nothing',
            [],
        )
    return '', steering


def steered_reason(
    name: str, checker: str, steering: list[tuple[int, str]]
) -> str:
    """Why one checker cannot judge a typed-use file, '' when it reads none of the comments.

    A comment that a checker reads switches something off on both trees,
    so that checker is clean on both for whatever the comment covers.
    """  # noqa: E501
    read: list[str] = [
        f'line {line} "{comment}"'
        for line, comment in steering
        if checker in readers(comment)
    ]
    if not read:
        return ''
    return (
        f'{name} tells {checker} what to ignore or how to check, which '
        f'hides a break on both trees: {", ".join(read)}'
    )


def unsteered_findings(
    checker: Checker,
    steering: list[tuple[int, str]],
    pair: Pair,
    names: list[str],
    typed_use: pathlib.Path,
    work: pathlib.Path,
) -> list[Finding]:
    """The findings of one checker, or its skip when a comment in the typed-use file steers it."""  # noqa: E501
    reason: str = steered_reason(typed_use.name, checker.name, steering)
    if reason:
        return [
            Finding('skip', f'typing {pair.version}', checker.name, reason)
        ]
    return checker_findings(checker, pair, names, typed_use, work)


def typing_findings(
    pair: Pair,
    names: list[str],
    typed_use: pathlib.Path | None,
    work: pathlib.Path,
) -> list[Finding]:
    """The typing check on one interpreter: all five checkers, side by side."""
    if typed_use is None:
        return [
            Finding('skip', 'typing', 'typed use', 'no --typed-use file given')
        ]
    reason, steering = inspected(typed_use, names)
    if reason:
        return [Finding('skip', 'typing', 'typed use', reason)]
    unusable: list[Finding] = tree_findings(pair, names)
    if unusable:
        return unusable
    # The checkers are subprocesses that share nothing, so they run next to
    # each other. The two trees of one checker run one after the other.
    with concurrent.futures.ThreadPoolExecutor(len(CHECKERS)) as pool:
        futures: list[concurrent.futures.Future[list[Finding]]] = [
            pool.submit(
                unsteered_findings,
                checker,
                steering,
                pair,
                names,
                typed_use,
                work,
            )
            for checker in CHECKERS
        ]
        found: list[Finding] = [
            finding for future in futures for finding in future.result()
        ]
    return venv_findings(pair, names) + found


def typed_use_file(value: str) -> pathlib.Path:
    """The ``--typed-use`` argument as a path, refused when it is not a file."""  # noqa: E501
    path: pathlib.Path = pathlib.Path(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError(f'{value} is not a file')
    return path.resolve()
