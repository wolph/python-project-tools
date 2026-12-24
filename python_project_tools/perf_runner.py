"""Measure a workload file against one installed tree and print JSON.

Runs inside the interpreter under test, so it uses the standard library
only and works on Python 3.9 and later. ``ppt check-perf`` starts it once
per measurement, in a fresh process::

    python -I -S perf_runner.py --path <target-dir> --site <site-dir>
        --package spamutils --workload <file> --mode time|memory|import
        [--case 'spamutils.to_int [default]' ...]

The directory given with --path goes first on sys.path, and every package
named with --package must come from it. A package that was imported from
anywhere else ends the run with exit status 2, because a check that
measures the working tree on both sides finds no difference and passes.
The same status reports a workload file that cannot be used.

The workload file is loaded by its path. Neither its directory nor the
checkout it lives in is put on sys.path.

* ``--mode time``: seconds per call of every case, the best of five repeats.
* ``--mode memory``: peak traced bytes of one call of every case.
* ``--mode import``: seconds to import the packages in this fresh process.

A case that raises is recorded as its error, such as ``TypeError: message``,
in place of its figure.

With ``--case`` the time and memory modes measure the named cases alone, in
the order of the workload. ``ppt check-perf`` measures a case that looks
slow a second time this way, without paying for the whole workload again.

The time and memory modes also report, per case, whether its dotted name
exists in the tree: true, false, or the reason it could not be told. A case
that raises on the old release is only a new function when its name is
proven absent there.

The workload file may define ``ACCEPTED`` next to ``WORKLOAD``: per case a
pair of the release a slowdown was accepted against and the reason. The
import of the package runs no case, so its entry has the key the report
prints for it, such as ``import spamutils``. The time and memory modes
print the entries as they were written. What they mean for a finding is
decided by ``ppt check-perf``.
"""

from __future__ import annotations

import sys
import time

# Nothing else is imported up here, and the command line is parsed by hand.
# A module this script loads before the import is timed is a module whose
# cost the measurement no longer sees: argparse, json and pathlib bring in
# os, re, enum, functools and collections, and a package that starts to
# import one of those would look as fast as before. Every other import
# sits in the function that needs it, after the timing.
TYPE_CHECKING: bool = False
if TYPE_CHECKING:
    import types
    from collections.abc import Callable, Iterable
    from typing import TextIO

MODES: tuple[str, ...] = ('time', 'memory', 'import')
FLAGS: tuple[str, ...] = (
    '--path',
    '--site',
    '--package',
    '--workload',
    '--mode',
    '--case',
)
USAGE: str = (
    'usage: python -I -S perf_runner.py --path DIR [--site DIR ...] '
    '--package NAME [--package NAME ...] --workload FILE '
    '--mode time|memory|import [--case KEY ...]'
)
REPEATS: int = 5
WORKLOAD_MODULE: str = '__workload__'
KEY_PATTERN: str = r'[^\W\d]\w*(\.[^\W\d]\w*)*( \[[^\[\]]+\])?'


class RunnerError(Exception):
    """Nothing trustworthy can be measured, so the run ends with status 2."""


class Options:
    """The command line of one run."""

    def __init__(self, values: dict[str, list[str]]) -> None:
        """Take the values per flag, already checked by parse_args."""
        self.path: str = values['--path'][0]
        self.sites: list[str] = values['--site']
        self.packages: list[str] = values['--package']
        self.workload: str = values['--workload'][0]
        self.mode: str = values['--mode'][0]
        self.cases: list[str] = values['--case']


def parse_args(argv: list[str]) -> Options:
    """Parse ``--flag value`` pairs. --site, --package and --case repeat."""
    values: dict[str, list[str]] = {flag: [] for flag in FLAGS}
    for position in range(0, len(argv), 2):
        flag: str = argv[position]
        if flag not in values:
            raise RunnerError(f'unknown option {flag}\n{USAGE}')
        if position + 1 == len(argv):
            raise RunnerError(f'{flag} needs a value\n{USAGE}')
        values[flag].append(argv[position + 1])
    for flag in ('--path', '--workload', '--mode'):
        if len(values[flag]) != 1:
            raise RunnerError(f'{flag} is needed exactly once\n{USAGE}')
    if not values['--package']:
        raise RunnerError(f'--package is needed at least once\n{USAGE}')
    if values['--mode'][0] not in MODES:
        raise RunnerError(f'unknown mode {values["--mode"][0]}\n{USAGE}')
    if values['--case'] and values['--mode'][0] == 'import':
        # Refused and not ignored: a caller that names a case expects that
        # case to be measured, and the import of the package runs none.
        raise RunnerError(
            '--case does not go with --mode import, which runs no case\n'
            f'{USAGE}'
        )
    return Options(values)


def describe(error: BaseException) -> str:
    """An exception as ``TypeError: message``, the form the report shows."""
    text: str = str(error)
    name: str = type(error).__name__
    return f'{name}: {text}' if text else name


def checked_workload(
    module: types.ModuleType, path: str
) -> dict[str, Callable[[], object]]:
    """The WORKLOAD dict of a loaded workload file, refused when malformed."""
    import re

    workload: object = getattr(module, 'WORKLOAD', None)
    if not isinstance(workload, dict):
        raise RunnerError(f'the workload {path} defines no WORKLOAD dict')
    if not workload:
        # The import of the package alone would satisfy every later check,
        # and the run would read as measured with nothing timed.
        raise RunnerError(
            'the workload defines no cases, so nothing of the package '
            f'would be measured: {path}'
        )
    for key, case in workload.items():
        if not isinstance(key, str) or not re.fullmatch(KEY_PATTERN, key):
            raise RunnerError(
                f'WORKLOAD key {key!r} is not a dotted name with an '
                'optional label, such as "spam.eggs [label]"'
            )
        if not callable(case):
            raise RunnerError(f'WORKLOAD[{key!r}] is not callable')
    return workload


def is_pair(value: object) -> bool:
    """True for a release and a reason: two strings with text in them."""
    # The type comes first, because a string of two characters is a
    # sequence of two non-empty strings as well.
    return (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and all(isinstance(part, str) and bool(part.strip()) for part in value)
    )


def import_key(packages: Iterable[str]) -> str:
    """What the import of the packages is called, in a report and a key."""
    return f'import {", ".join(packages)}'


def checked_accepted(
    module: types.ModuleType,
    workload: dict[str, Callable[[], object]],
    packages: list[str],
) -> dict[str, list[str]]:
    """The ACCEPTED dict of a loaded workload file, refused when malformed.

    A workload without one accepts nothing, which is the normal case. An
    entry that cannot be used ends the run. Read as nothing accepted, it
    would bring back a failure the maintainer has ruled on already,
    without a word about the entry that was meant to stop it.

    A key is a key of WORKLOAD or the import of the packages. The second
    can never be the first, because a key of WORKLOAD holds no space in
    front of anything but its label.
    """
    accepted: object = getattr(module, 'ACCEPTED', {})
    if not isinstance(accepted, dict):
        raise RunnerError(f'ACCEPTED is not a dict: {accepted!r}')
    imported: str = import_key(packages)
    for key, value in accepted.items():
        if key not in workload and key != imported:
            # A misspelt key would accept nothing and say nothing.
            raise RunnerError(
                f'ACCEPTED key {key!r} is not a key of WORKLOAD and not '
                f'{imported!r}, the import of the package'
            )
        if not is_pair(value):
            raise RunnerError(
                f'ACCEPTED[{key!r}] is not a pair of the release and the '
                f'reason, two non-empty strings: {value!r}'
            )
    return {key: list(value) for key, value in accepted.items()}


def chosen(
    workload: dict[str, Callable[[], object]], cases: list[str]
) -> dict[str, Callable[[], object]]:
    """The cases to measure: all of them, or the ones --case names.

    The order of the workload is kept, so a case runs after the same cases
    as in a whole run and never before one of them. A name that is no key
    of the workload ends the run: left out, it would read as measured.
    """
    if not cases:
        return workload
    for key in cases:
        if key not in workload:
            raise RunnerError(f'--case {key!r} is not a key of WORKLOAD')
    return {key: case for key, case in workload.items() if key in cases}


def workload_line(error: BaseException, path: str) -> int | None:
    """The last line of the workload file that an error passed through."""
    line: int | None = None
    if isinstance(error, SyntaxError) and error.filename == path:
        # A file that does not compile has no frame of its own.
        line = error.lineno
    trace: types.TracebackType | None = error.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_filename == path:
            line = trace.tb_lineno
        trace = trace.tb_next
    return line


def load_module(path: str) -> types.ModuleType:
    """Execute the workload file and return it as a module.

    The file is compiled from its path and executed in a fresh module, so
    sys.path stays as it is and no bytecode is written next to the file.
    """
    import types

    module: types.ModuleType = types.ModuleType(WORKLOAD_MODULE)
    module.__file__ = path
    # Registered so that pickle and dataclasses find the module of a class
    # the workload defines.
    sys.modules[WORKLOAD_MODULE] = module
    try:
        with open(path, 'rb') as file:
            code: types.CodeType = compile(file.read(), path, 'exec')
        exec(code, module.__dict__)
    except Exception as error:  # noqa: BLE001 - whatever the workload raises is the report
        line: int | None = workload_line(error, path)
        where: str = '' if line is None else f', line {line}'
        raise RunnerError(
            f'the workload {path} did not load{where}: {describe(error)}'
        ) from None
    return module


def check_origins(packages: list[str], path: str) -> None:
    """Refuse a measurement of a package that was imported from elsewhere."""
    import pathlib

    root: pathlib.Path = pathlib.Path(path).resolve()
    for name in packages:
        module: types.ModuleType | None = sys.modules.get(name)
        if module is None:
            continue
        location: str | None = getattr(module, '__file__', None)
        if (
            location is None
            or root not in pathlib.Path(location).resolve().parents
        ):
            raise RunnerError(
                f'{name} imported from {location}, not from {root}'
            )


def check_imported(packages: list[str]) -> None:
    """Refuse a workload that ran without importing any of the packages."""
    if not any(name in sys.modules for name in packages):
        # The origin check has nothing to look at then, and it would pass
        # a run that measured no code of the tree at all.
        raise RunnerError(
            f'the workload imported none of {", ".join(packages)}, so '
            'nothing of the tree under --path was measured'
        )


def seconds_per_call(case: Callable[[], object]) -> float:
    """The best of five timings of a case, in seconds per call."""
    import timeit

    timer: timeit.Timer = timeit.Timer(case)
    loops: int = timer.autorange()[0]
    return min(timer.repeat(repeat=REPEATS, number=loops)) / loops


def peak_bytes(case: Callable[[], object]) -> int:
    """The peak of the memory traced during one call of a case."""
    import gc
    import tracemalloc

    # The first call pays for caches and lazy imports, which are not what
    # one more call costs.
    case()
    gc.collect()
    tracemalloc.start()
    try:
        case()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


MEASURES: dict[str, Callable[[Callable[[], object]], float]] = {
    'time': seconds_per_call,
    'memory': peak_bytes,
}


def outcome(
    measure: Callable[[Callable[[], object]], float],
    case: Callable[[], object],
) -> float | str:
    """The figure of one case, or its error when the case raises."""
    try:
        return measure(case)
    except Exception as error:  # noqa: BLE001 - a case that raises is a result
        return describe(error)


def submodule(parent: object, part: str) -> types.ModuleType | None:
    """The submodule of a package that one part of a dotted name stands for.

    None when the parent is no package or has no such submodule. An import
    that raises is not caught here: a module that exists and cannot be
    imported is not a module that is absent.
    """
    import importlib.util

    if not isinstance(parent, type(sys)) or not hasattr(parent, '__path__'):
        return None
    name: str = f'{parent.__name__}.{part}'
    if importlib.util.find_spec(name) is None:
        return None
    __import__(name)
    return sys.modules[name]


def attribute(parent: object, part: str, absent: object) -> object:
    """An attribute of the parent, or the absent marker when it has none.

    A lazy export that fails to import its module often turns the
    ImportError into an AttributeError. The name is there and could not be
    loaded, so the import error behind the AttributeError is raised in its
    place. Two origins leave the name absent: anything that is no import
    error, such as a KeyError of a table of lazy names, and a lazy
    submodule import that found no module of this very name.
    """
    try:
        return getattr(parent, part)
    except AttributeError as error:
        own: str = f'{getattr(parent, "__name__", "")}.{part}'
        behind: BaseException | None = error.__cause__ or error.__context__
        seen: list[BaseException] = [error]
        while behind is not None and behind not in seen:
            if isinstance(behind, ModuleNotFoundError) and behind.name == own:
                return absent
            if isinstance(behind, ImportError):
                raise behind from None
            seen.append(behind)
            behind = behind.__cause__ or behind.__context__
        return absent


def name_exists(name: str) -> bool | str:
    """Whether a dotted name resolves in the tree this process runs against.

    True or False when that is proven. Anything else that happens on the
    way (a module that is there and raises while it is imported, a lazy
    name that raises something other than AttributeError) is returned as
    its error, because the name is then neither found nor proven absent.
    The same goes for an AttributeError that hides a failed import.
    """
    import importlib.util

    parts: list[str] = name.split('.')
    absent: object = object()
    try:
        if importlib.util.find_spec(parts[0]) is None:
            return False
        found: object = __import__(parts[0])
        for part in parts[1:]:
            # The longest module prefix wins over an attribute of the same
            # name, the way an import statement resolves it.
            module: types.ModuleType | None = submodule(found, part)
            found = (
                attribute(found, part, absent) if module is None else module
            )
            if found is absent:
                return False
    except (Exception, SystemExit) as error:  # noqa: BLE001 - whatever the lookup raises is the answer
        return describe(error)
    return True


def names_exist(keys: Iterable[str]) -> dict[str, bool | str]:
    """Per workload key whether the name before its label exists."""
    known: dict[str, bool | str] = {}
    names: dict[str, bool | str] = {}
    for key in keys:
        name: str = key.split(' [')[0]
        if name not in known:
            known[name] = name_exists(name)
        names[key] = known[name]
    return names


def import_seconds(packages: list[str]) -> float | str:
    """Seconds it takes to import the packages, or the error it raised."""
    start: float = time.perf_counter()
    try:
        for name in packages:
            # The builtin, because importlib is one more module to load.
            __import__(name)
    except Exception as error:  # noqa: BLE001 - an import that raises is a result
        return describe(error)
    return time.perf_counter() - start


def measure(options: Options) -> dict[str, object]:
    """Run one mode and return what is printed as JSON."""
    result: dict[str, object] = {
        'mode': options.mode,
        'python': sys.version.split()[0],
    }
    if options.mode == 'import':
        result['import'] = import_seconds(options.packages)
    else:
        module: types.ModuleType = load_module(options.workload)
        workload: dict[str, Callable[[], object]] = checked_workload(
            module, options.workload
        )
        # Before the cases run, so a slip in an entry does not cost the
        # minutes of a measurement first. Checked against the whole
        # workload, also when --case asks for a part of it.
        result['accepted'] = checked_accepted(
            module, workload, options.packages
        )
        cases: dict[str, Callable[[], object]] = chosen(
            workload, options.cases
        )
        # Checked before the cases run as well, so a wrong tree is not
        # measured for minutes before it is refused.
        check_origins(options.packages, options.path)
        result['cases'] = {
            key: outcome(MEASURES[options.mode], case)
            for key, case in cases.items()
        }
        check_imported(options.packages)
        # After the cases, because looking a name up imports its module and
        # an import before the measurement hides what a first call costs.
        result['names'] = names_exist(cases)
    # A case and a lookup can import the package, so the final word comes
    # last.
    check_origins(options.packages, options.path)
    return result


def main(argv: list[str]) -> int:
    """Measure and print JSON, or exit 2 when nothing can be trusted."""
    # The JSON is the only thing the caller reads from stdout, so whatever
    # the package or the workload prints goes to stderr.
    stdout: TextIO = sys.stdout
    sys.stdout = sys.stderr
    try:
        options: Options = parse_args(argv)
        sys.path.insert(0, options.path)
        # Appended, so --path wins, and added as plain entries, so the
        # .pth files of a site directory never run.
        sys.path.extend(options.sites)
        result: dict[str, object] = measure(options)
    except RunnerError as error:
        print(error, file=sys.stderr)  # noqa: T201
        return 2
    finally:
        sys.stdout = stdout
    import json

    json.dump(result, sys.stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
