"""Tests for the runner that measures a workload inside an interpreter.

Every test starts the runner the way ``ppt check-perf`` does: in a fresh
process, isolated with ``-I -S``, with its working directory outside the
package.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import textwrap

import pytest

from python_project_tools import perf_runner

PACKAGE: str = """
    def to_int(text, default=0):
        digits = ''.join(c for c in text if c.isdigit())
        return int(digits) if digits else default


    def buffer(size):
        return bytearray(size)


    def boom():
        raise TypeError('spam is not eggs')
"""

WORKLOAD: str = """
    import spamlib

    WORKLOAD = {
        'spamlib.to_int': lambda: spamlib.to_int('spam 123 eggs'),
        'spamlib.buffer [large]': lambda: spamlib.buffer(200_000),
    }
"""


def make_package(root: pathlib.Path, source: str = PACKAGE) -> pathlib.Path:
    """Write a one-module package named spamlib under root."""
    package: pathlib.Path = root / 'spamlib'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(textwrap.dedent(source))
    return root


def make_workload(directory: pathlib.Path, source: str) -> pathlib.Path:
    """Write a workload file in its own directory, away from the package."""
    directory.mkdir(parents=True, exist_ok=True)
    workload: pathlib.Path = directory / 'workload.py'
    workload.write_text(textwrap.dedent(source))
    return workload


def run_runner(
    target: pathlib.Path,
    workload: pathlib.Path,
    mode: str,
    cwd: pathlib.Path,
    sites: tuple[pathlib.Path, ...] = (),
    cases: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Run perf_runner.py the way check_perf does."""
    extra: list[str] = [arg for site in sites for arg in ('--site', str(site))]
    only: list[str] = [arg for case in cases for arg in ('--case', case)]
    return subprocess.run(
        [
            sys.executable,
            '-I',
            '-S',
            perf_runner.__file__,
            '--path',
            str(target),
            *extra,
            '--package',
            'spamlib',
            '--workload',
            str(workload),
            '--mode',
            mode,
            *only,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def target(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_package(tmp_path / 'target')


@pytest.fixture
def workload(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_workload(tmp_path / 'benchmarks', WORKLOAD)


def test_time_mode_gives_seconds_per_call_and_records_a_raising_case(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        """
        import spamlib

        WORKLOAD = {
            'spamlib.boom': lambda: spamlib.boom(),
            'spamlib.to_int': lambda: spamlib.to_int('spam 123 eggs'),
        }
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'time', tmp_path
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, object] = json.loads(done.stdout)
    assert result['mode'] == 'time'
    assert result['python'] == sys.version.split()[0]
    cases: dict[str, object] = result['cases']  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    # The case that raises is recorded, and the runner goes on to the next.
    assert cases['spamlib.boom'] == 'TypeError: spam is not eggs'
    seconds: object = cases['spamlib.to_int']
    assert isinstance(seconds, float)
    # One call of to_int takes microseconds, never a whole millisecond.
    assert 0 < seconds < 1e-3


def test_memory_mode_gives_the_peak_in_bytes(
    tmp_path: pathlib.Path, target: pathlib.Path, workload: pathlib.Path
) -> None:
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, object] = json.loads(done.stdout)
    assert result['mode'] == 'memory'
    cases: dict[str, int] = result['cases']  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    assert 200_000 <= cases['spamlib.buffer [large]'] < 210_000
    assert 0 < cases['spamlib.to_int'] < 10_000


def test_memory_mode_records_a_raising_case(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        """
        import spamlib

        WORKLOAD = {
            'spamlib.missing': lambda: spamlib.missing(),
            'spamlib.buffer': lambda: spamlib.buffer(50_000),
        }
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    cases: dict[str, object] = json.loads(done.stdout)['cases']
    error: object = cases['spamlib.missing']
    assert isinstance(error, str)
    assert error.startswith('AttributeError: ')
    assert isinstance(cases['spamlib.buffer'], int)


def test_import_mode_times_the_import_of_the_package(
    tmp_path: pathlib.Path, workload: pathlib.Path
) -> None:
    slow: pathlib.Path = make_package(
        tmp_path / 'slow', 'import time\n\ntime.sleep(0.05)\n'
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        slow, workload, 'import', tmp_path
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, object] = json.loads(done.stdout)
    assert result['mode'] == 'import'
    seconds: object = result['import']
    assert isinstance(seconds, float)
    assert 0.05 <= seconds < 5


def test_import_mode_records_an_import_that_raises(
    tmp_path: pathlib.Path, workload: pathlib.Path
) -> None:
    broken: pathlib.Path = make_package(
        tmp_path / 'broken', "raise RuntimeError('no spam today')\n"
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        broken, workload, 'import', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['import'] == 'RuntimeError: no spam today'


def test_workload_that_does_not_load_is_reported_without_a_traceback(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks', 'import spamlib\n\nEGGS = 1 / 0\n'
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'time', tmp_path
    )
    assert done.returncode == 2
    assert done.stdout == ''
    # The line of the workload that failed is part of the reason.
    assert (
        'did not load, line 3: ZeroDivisionError: division by zero'
        in done.stderr
    )
    assert 'Traceback' not in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1


def test_workload_that_fails_inside_a_function_names_its_own_line(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    # The error is raised in the package, and the line that matters to the
    # reader is the last one of the workload file it passed through.
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        'import spamlib\n'
        '\n'
        'def build():\n'
        '    return spamlib.boom()\n'
        '\n'
        'WORKLOAD = build()\n',
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'time', tmp_path
    )
    assert done.returncode == 2
    assert 'did not load, line 4: TypeError: spam is not eggs' in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1


def test_workload_with_a_syntax_error_names_the_line(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks', 'import spamlib\n\nWORKLOAD = = 3\n'
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'time', tmp_path
    )
    assert done.returncode == 2
    assert 'did not load, line 3: SyntaxError: ' in done.stderr
    assert 'Traceback' not in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1


@pytest.mark.parametrize(
    ('source', 'message'),
    [
        ('import spamlib\n', 'defines no WORKLOAD dict'),
        # Nothing of the package would be timed, so this is not a pass.
        ('import spamlib\n\nWORKLOAD = {}\n', 'the workload defines no cases'),
        ('WORKLOAD = [lambda: 1]\n', 'defines no WORKLOAD dict'),
        ("WORKLOAD = {'spamlib.to_int': 3}\n", 'is not callable'),
        ("WORKLOAD = {'spamlib.to_int[x]': print}\n", 'is not a dotted name'),
        ("WORKLOAD = {'import spamlib': print}\n", 'is not a dotted name'),
        ('WORKLOAD = {3: print}\n', 'is not a dotted name'),
    ],
)
def test_workload_without_a_usable_dict_ends_in_status_2(
    tmp_path: pathlib.Path,
    target: pathlib.Path,
    source: str,
    message: str,
) -> None:
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', source)
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 2
    assert message in done.stderr
    assert 'Traceback' not in done.stderr


ACCEPTING: str = """
    import spamlib

    WORKLOAD = {
        'spamlib.to_int': lambda: spamlib.to_int('spam 123 eggs'),
        'spamlib.buffer [large]': lambda: spamlib.buffer(200_000),
    }
    ACCEPTED = {
        'spamlib.buffer [large]': ('4.1.4', 'trades time for memory, #257'),
        'spamlib.to_int': ['v4.1.4', 'a list is a pair as well'],
    }
"""


def test_accepted_entries_are_printed_the_way_they_were_written(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', ACCEPTING)
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['accepted'] == {
        'spamlib.buffer [large]': ['4.1.4', 'trades time for memory, #257'],
        'spamlib.to_int': ['v4.1.4', 'a list is a pair as well'],
    }


def test_time_mode_prints_the_accepted_entries_as_well(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        """
        import spamlib

        WORKLOAD = {'spamlib.to_int': lambda: spamlib.to_int('spam 123')}
        ACCEPTED = {'spamlib.to_int': ('4.1.4', 'spam for eggs')}
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'time', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['accepted'] == {
        'spamlib.to_int': ['4.1.4', 'spam for eggs']
    }


IMPORT_ACCEPTING: str = """
    import spamlib

    WORKLOAD = {'spamlib.to_int': lambda: spamlib.to_int('spam 123')}
    ACCEPTED = {'import spamlib': ('4.1.4', 'two more converters, #9')}
"""


@pytest.mark.parametrize('mode', ['time', 'memory'])
def test_import_of_the_package_can_be_accepted(
    tmp_path: pathlib.Path, target: pathlib.Path, mode: str
) -> None:
    # The key is the subject the report prints for the import, and it is
    # no key of WORKLOAD, because the import runs no case.
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks', IMPORT_ACCEPTING
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, mode, tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['accepted'] == {
        'import spamlib': ['4.1.4', 'two more converters, #9']
    }


def test_refused_accepted_key_names_the_key_of_the_import(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        'import spamlib\n\n'
        "WORKLOAD = {'spamlib.to_int': spamlib.boom}\n"
        "ACCEPTED = {'import eggs': ('4.1.4', 'spam')}\n",
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'time', tmp_path
    )
    assert done.returncode == 2
    assert (
        "ACCEPTED key 'import eggs' is not a key of WORKLOAD and not "
        "'import spamlib', the import of the package\n"
    ) in done.stderr


@pytest.mark.parametrize('accepted', ['', 'ACCEPTED = {}'])
def test_workload_without_accepted_entries_prints_none(
    tmp_path: pathlib.Path, target: pathlib.Path, accepted: str
) -> None:
    # A workload without ACCEPTED is the normal case.
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        'import spamlib\n\n'
        f"WORKLOAD = {{'spamlib.to_int': spamlib.boom}}\n{accepted}\n",
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['accepted'] == {}


def test_import_mode_does_not_read_the_workload_for_accepted_entries(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', ACCEPTING)
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'import', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert 'accepted' not in json.loads(done.stdout)


NO_PAIR: str = 'is not a pair of the release and the reason'


@pytest.mark.parametrize(
    ('accepted', 'message'),
    [
        ("['spamlib.to_int']", 'ACCEPTED is not a dict'),
        ('None', 'ACCEPTED is not a dict'),
        (
            "{'spamlib.fry': ('4.1.4', 'spam')}",
            "ACCEPTED key 'spamlib.fry' is not a key of WORKLOAD",
        ),
        # The label is part of the key.
        (
            "{'spamlib.to_int [x]': ('4.1.4', 'spam')}",
            "ACCEPTED key 'spamlib.to_int [x]' is not a key of WORKLOAD",
        ),
        (
            "{3: ('4.1.4', 'spam')}",
            'ACCEPTED key 3 is not a key of WORKLOAD',
        ),
        # The import of another package, and the word alone, accept nothing.
        (
            "{'import eggs': ('4.1.4', 'spam')}",
            "ACCEPTED key 'import eggs' is not a key of WORKLOAD",
        ),
        (
            "{'import': ('4.1.4', 'spam')}",
            "ACCEPTED key 'import' is not a key of WORKLOAD",
        ),
        ("{'import spamlib': ('4.1.4',)}", NO_PAIR),
        # A string of two characters is two non-empty strings, and no pair.
        ("{'spamlib.to_int': 'ab'}", NO_PAIR),
        ("{'spamlib.to_int': ('4.1.4',)}", NO_PAIR),
        ("{'spamlib.to_int': ('4.1.4', 'spam', 'eggs')}", NO_PAIR),
        ("{'spamlib.to_int': (4, 'spam')}", NO_PAIR),
        ("{'spamlib.to_int': ('4.1.4', None)}", NO_PAIR),
        ("{'spamlib.to_int': ('', 'spam')}", NO_PAIR),
        ("{'spamlib.to_int': ('4.1.4', '')}", NO_PAIR),
        ("{'spamlib.to_int': ('4.1.4', '  ')}", NO_PAIR),
        ("{'spamlib.to_int': {'4.1.4': 'spam', 'eggs': 'ham'}}", NO_PAIR),
    ],
)
def test_accepted_entries_that_cannot_be_used_end_in_status_2(
    tmp_path: pathlib.Path,
    target: pathlib.Path,
    accepted: str,
    message: str,
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        'import spamlib\n\n'
        "WORKLOAD = {'spamlib.to_int': spamlib.boom}\n"
        f'ACCEPTED = {accepted}\n',
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert message in done.stderr
    assert 'Traceback' not in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1


def test_missing_workload_file_ends_in_status_2(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    done: subprocess.CompletedProcess[str] = run_runner(
        target, tmp_path / 'nowhere.py', 'memory', tmp_path
    )
    assert done.returncode == 2
    assert 'did not load' in done.stderr
    assert 'FileNotFoundError' in done.stderr


def test_copy_that_wins_on_sys_path_ends_in_status_2(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    # A benchmark file that puts its own checkout first on sys.path is the
    # usual way the new code ends up being measured on both sides.
    checkout: pathlib.Path = make_package(tmp_path / 'checkout')
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        f"""
        import sys

        sys.path.insert(0, {str(checkout)!r})

        import spamlib

        WORKLOAD = {{'spamlib.to_int': lambda: spamlib.to_int('1')}}
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert 'spamlib imported from' in done.stderr
    assert str(checkout.resolve() / 'spamlib') in done.stderr
    assert f'not from {target.resolve()}' in done.stderr


def test_case_that_imports_the_wrong_copy_late_ends_in_status_2(
    tmp_path: pathlib.Path,
) -> None:
    # The target lacks the package, so the import inside the case finds
    # the copy in the site directory, after the workload has loaded.
    empty: pathlib.Path = tmp_path / 'empty'
    empty.mkdir()
    site: pathlib.Path = make_package(tmp_path / 'site')
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        """
        def case():
            import spamlib

            return spamlib.to_int('1')


        WORKLOAD = {'spamlib.to_int': case}
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        empty, workload, 'memory', tmp_path, sites=(site,)
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert f'not from {empty.resolve()}' in done.stderr


def test_import_mode_refuses_a_package_from_a_site_directory(
    tmp_path: pathlib.Path, workload: pathlib.Path
) -> None:
    empty: pathlib.Path = tmp_path / 'empty'
    empty.mkdir()
    site: pathlib.Path = make_package(tmp_path / 'site')
    done: subprocess.CompletedProcess[str] = run_runner(
        empty, workload, 'import', tmp_path, sites=(site,)
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert f'not from {empty.resolve()}' in done.stderr


def test_copy_in_the_working_directory_does_not_shadow_the_target(
    tmp_path: pathlib.Path, target: pathlib.Path, workload: pathlib.Path
) -> None:
    checkout: pathlib.Path = make_package(
        tmp_path / 'checkout', "raise RuntimeError('the wrong spam')\n"
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', checkout
    )
    assert done.returncode == 0, done.stderr
    assert 'spamlib.to_int' in json.loads(done.stdout)['cases']


def test_workload_directory_is_not_put_on_sys_path(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        'import helper\n\nWORKLOAD = {}\n',
    )
    (workload.parent / 'helper.py').write_text('EGGS = 1\n')
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 2
    assert "No module named 'helper'" in done.stderr


def test_workload_is_loaded_without_leaving_bytecode_behind(
    tmp_path: pathlib.Path, target: pathlib.Path, workload: pathlib.Path
) -> None:
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in workload.parent.iterdir()) == ['workload.py']


def test_output_of_the_workload_stays_out_of_the_json(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        """
        import spamlib

        print('loading the spam')


        def noisy():
            print('frying the eggs')
            return spamlib.to_int('1')


        WORKLOAD = {'spamlib.to_int': noisy}
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert 'spamlib.to_int' in json.loads(done.stdout)['cases']
    assert 'loading the spam' in done.stderr
    assert 'frying the eggs' in done.stderr


def test_dependency_is_imported_from_a_site_directory(
    tmp_path: pathlib.Path, workload: pathlib.Path
) -> None:
    target: pathlib.Path = make_package(
        tmp_path / 'target', 'import eggs\n' + textwrap.dedent(PACKAGE)
    )
    site: pathlib.Path = tmp_path / 'site'
    site.mkdir()
    (site / 'eggs.py').write_text('EGGS = 3\n')
    # A .pth file is what -S keeps from running.
    (site / 'ham.pth').write_text('import sys; sys.exit(13)\n')
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path, sites=(site,)
    )
    assert done.returncode == 0, done.stderr
    assert 'spamlib.to_int' in json.loads(done.stdout)['cases']


def test_import_mode_loads_nothing_before_the_package(
    tmp_path: pathlib.Path, workload: pathlib.Path
) -> None:
    # A module the runner has loaded before the timing is a module whose
    # cost the import time no longer shows, so the package reports what it
    # found loaded and the bare interpreter is the yardstick.
    bare: subprocess.CompletedProcess[str] = subprocess.run(
        [
            sys.executable,
            '-I',
            '-S',
            '-c',
            'import sys; print(" ".join(sorted(sys.modules)))',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    reporter: pathlib.Path = make_package(
        tmp_path / 'reporter',
        """
        import sys

        raise RuntimeError(' '.join(sorted(sys.modules)))
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        reporter, workload, 'import', tmp_path
    )
    assert done.returncode == 0, done.stderr
    error: str = json.loads(done.stdout)['import']
    assert error.startswith('RuntimeError: ')
    loaded: set[str] = set(error.removeprefix('RuntimeError: ').split())
    assert loaded - set(bare.stdout.split()) == {'__future__', 'spamlib'}


def test_import_mode_keeps_output_of_the_package_out_of_the_json(
    tmp_path: pathlib.Path, workload: pathlib.Path
) -> None:
    noisy: pathlib.Path = make_package(
        tmp_path / 'noisy', "print('importing the spam')\n"
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        noisy, workload, 'import', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert isinstance(json.loads(done.stdout)['import'], float)
    assert 'importing the spam' in done.stderr


@pytest.mark.parametrize(
    ('argv', 'message'),
    [
        (['--spam', 'eggs'], 'unknown option --spam'),
        (['--path'], '--path needs a value'),
        (['--path', 'a', '--path', 'b'], '--path is needed exactly once'),
        (['--path', 'a', '--workload', 'w', '--mode', 'time'], '--package'),
        (
            [
                '--path',
                'a',
                '--workload',
                'w',
                '--mode',
                'fry',
                '--package',
                'p',
            ],
            'unknown mode fry',
        ),
        (['--path', 'a', '--case'], '--case needs a value'),
        (
            [
                '--path',
                'a',
                '--workload',
                'w',
                '--mode',
                'import',
                '--package',
                'p',
                '--case',
                'p.fry',
            ],
            '--case does not go with --mode import',
        ),
    ],
)
def test_command_line_that_cannot_be_used_ends_in_status_2(
    tmp_path: pathlib.Path, argv: list[str], message: str
) -> None:
    done: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, '-I', '-S', perf_runner.__file__, *argv],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert message in done.stderr
    assert 'usage: python -I -S perf_runner.py' in done.stderr
    assert 'Traceback' not in done.stderr


def test_workload_that_never_imports_the_package_ends_in_status_2(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    # Without an import there is no tree to prove, and nothing of the
    # package was measured either.
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        "WORKLOAD = {'spamlib.to_int': lambda: int('123')}\n",
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert 'the workload imported none of spamlib' in done.stderr


# Whether the name of a case exists in the tree.

NAMED: str = """
    import importlib

    LIMIT = 3


    def to_int(text, default=0):
        return int(text or default)


    class Client:
        def fry(self):
            return 'spam'


    LAZY = {}


    def __getattr__(name):
        if name == 'lazy':
            raise RuntimeError('no spam today')
        if name == 'needs_six':
            try:
                import six
            except ImportError:
                raise AttributeError(name) from None
            return six.moves
        if name.startswith('table_'):
            try:
                return LAZY[name]
            except KeyError:
                raise AttributeError(name) from None
        # The usual lazy submodule: no such module means no such name.
        try:
            return importlib.import_module('.' + name, __name__)
        except ImportError:
            raise AttributeError(name) from None
"""


def make_named_package(root: pathlib.Path) -> pathlib.Path:
    """A spamlib with a submodule that imports and one that cannot."""
    make_package(root, NAMED)
    (root / 'spamlib' / 'eggs.py').write_text(
        'def scramble():\n    return 1\n'
    )
    # What an old release looks like once the new wheel dropped a dependency.
    (root / 'spamlib' / 'compat.py').write_text(
        'import six\n\n\ndef to_int(text):\n    return int(text)\n'
    )
    return root


def run_names(
    tmp_path: pathlib.Path, source: str, mode: str = 'memory'
) -> dict[str, dict[str, object]]:
    """Run a workload against the named package and return what it printed."""
    target: pathlib.Path = make_named_package(tmp_path / 'target')
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', source)
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, mode, tmp_path
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_runner_reports_per_key_whether_its_name_exists(
    tmp_path: pathlib.Path,
) -> None:
    result: dict[str, dict[str, object]] = run_names(
        tmp_path,
        """
        import spamlib

        WORKLOAD = {
            'spamlib.to_int': lambda: spamlib.to_int('1'),
            'spamlib.to_int [default]': lambda: spamlib.to_int('', 3),
            'spamlib.LIMIT': lambda: spamlib.LIMIT,
            'spamlib.Client.fry': lambda: spamlib.Client().fry(),
            'spamlib.eggs.scramble': lambda: spamlib.to_int('1'),
            'spamlib.fry': lambda: spamlib.fry(),
            'spamlib.Client.boil': lambda: spamlib.Client().boil(),
            'spamlib.ham.slice': lambda: spamlib.ham.slice(),
            'hamlib.fry': lambda: spamlib.to_int('1'),
        }
        """,
    )
    assert result['names'] == {
        'spamlib.to_int': True,
        # The label is not part of the name.
        'spamlib.to_int [default]': True,
        'spamlib.LIMIT': True,
        'spamlib.Client.fry': True,
        # A submodule the workload never imported is imported to look.
        'spamlib.eggs.scramble': True,
        'spamlib.fry': False,
        'spamlib.Client.boil': False,
        'spamlib.ham.slice': False,
        'hamlib.fry': False,
    }
    assert set(result['names']) == set(result['cases'])


@pytest.mark.parametrize('mode', ['time', 'memory'])
def test_module_that_exists_and_cannot_be_imported_is_not_reported_absent(
    tmp_path: pathlib.Path, mode: str
) -> None:
    # The case raises ModuleNotFoundError, which looks like a function the
    # old release lacks. The module is there, so the name is not proven
    # absent, and the reason it could not be told is reported in its place.
    result: dict[str, dict[str, object]] = run_names(
        tmp_path,
        """
        import spamlib


        def lazily():
            import spamlib.compat

            return spamlib.compat.to_int('1')


        WORKLOAD = {'spamlib.compat.to_int': lazily}
        """,
        mode,
    )
    reason: str = "ModuleNotFoundError: No module named 'six'"
    assert result['cases'] == {'spamlib.compat.to_int': reason}
    assert result['names'] == {'spamlib.compat.to_int': reason}


def test_lazy_name_that_raises_another_error_is_not_reported_absent(
    tmp_path: pathlib.Path,
) -> None:
    result: dict[str, dict[str, object]] = run_names(
        tmp_path,
        """
        import spamlib

        WORKLOAD = {
            'spamlib.lazy': lambda: spamlib.to_int('1'),
            'spamlib.lazy.fry': lambda: spamlib.to_int('1'),
            'spamlib.other': lambda: spamlib.to_int('1'),
        }
        """,
    )
    assert result['names'] == {
        'spamlib.lazy': 'RuntimeError: no spam today',
        'spamlib.lazy.fry': 'RuntimeError: no spam today',
        'spamlib.other': False,
    }


def test_lazy_name_that_hides_a_failed_import_is_not_reported_absent(
    tmp_path: pathlib.Path,
) -> None:
    # A lazy export that turns its ImportError into an AttributeError is
    # the dropped dependency again, one level down. The import error is
    # still attached to the AttributeError, and it is the answer.
    result: dict[str, dict[str, object]] = run_names(
        tmp_path,
        """
        import spamlib

        WORKLOAD = {
            'spamlib.needs_six': lambda: spamlib.needs_six,
            'spamlib.needs_six.urllib': lambda: spamlib.to_int('1'),
            'spamlib.table_spam': lambda: spamlib.to_int('1'),
            'spamlib.other': lambda: spamlib.to_int('1'),
        }
        """,
    )
    reason: str = "ModuleNotFoundError: No module named 'six'"
    assert result['cases']['spamlib.needs_six'] == 'AttributeError: needs_six'
    assert result['names'] == {
        'spamlib.needs_six': reason,
        'spamlib.needs_six.urllib': reason,
        # A lazy name that a table does not hold is plainly absent, also
        # when the AttributeError came out of a KeyError.
        'spamlib.table_spam': False,
        # And so is one whose own submodule was looked for and not found:
        # that import error says the name is absent, not that it broke.
        'spamlib.other': False,
    }


def test_names_are_resolved_after_the_cases_ran(
    tmp_path: pathlib.Path,
) -> None:
    # Looking a name up imports its module, and an import before the
    # measurement would hide what the first call of a case costs.
    result: dict[str, dict[str, object]] = run_names(
        tmp_path,
        """
        import sys

        import spamlib


        def early():
            if 'spamlib.eggs' in sys.modules:
                raise RuntimeError('resolved before the cases ran')
            return spamlib.to_int('1')


        WORKLOAD = {'spamlib.eggs.scramble': early}
        """,
    )
    assert isinstance(result['cases']['spamlib.eggs.scramble'], int)
    assert result['names'] == {'spamlib.eggs.scramble': True}


def test_module_that_exits_while_its_name_is_resolved_is_a_reason(
    tmp_path: pathlib.Path,
) -> None:
    target: pathlib.Path = make_named_package(tmp_path / 'target')
    (target / 'spamlib' / 'cli.py').write_text('raise SystemExit(0)\n')
    workload: pathlib.Path = make_workload(
        tmp_path / 'benchmarks',
        """
        import spamlib

        WORKLOAD = {'spamlib.cli.main': lambda: spamlib.to_int('1')}
        """,
    )
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['names'] == {
        'spamlib.cli.main': 'SystemExit: 0'
    }


def test_import_mode_reports_no_names(
    tmp_path: pathlib.Path, target: pathlib.Path, workload: pathlib.Path
) -> None:
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'import', tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert 'names' not in json.loads(done.stdout)


# A subset of the cases, for the second measurement of a slowdown.

THREE: str = """
    import spamlib

    WORKLOAD = {
        'spamlib.to_int': lambda: spamlib.to_int('spam 123 eggs'),
        'spamlib.buffer [large]': lambda: spamlib.buffer(200_000),
        'spamlib.boom': lambda: spamlib.boom(),
    }
    ACCEPTED = {'spamlib.to_int': ('4.1.4', 'spam for eggs')}
"""


@pytest.mark.parametrize('mode', ['time', 'memory'])
def test_case_option_measures_that_case_alone(
    tmp_path: pathlib.Path, target: pathlib.Path, mode: str
) -> None:
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', THREE)
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, mode, tmp_path, cases=('spamlib.buffer [large]',)
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, dict[str, object]] = json.loads(done.stdout)
    assert list(result['cases']) == ['spamlib.buffer [large]']
    assert isinstance(result['cases']['spamlib.buffer [large]'], (int, float))
    # The parent refuses names that are not the names of the cases.
    assert result['names'] == {'spamlib.buffer [large]': True}


def test_case_option_repeats_and_keeps_the_order_of_the_workload(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', THREE)
    done: subprocess.CompletedProcess[str] = run_runner(
        target,
        workload,
        'memory',
        tmp_path,
        cases=('spamlib.boom', 'spamlib.to_int', 'spamlib.boom'),
    )
    assert done.returncode == 0, done.stderr
    cases: dict[str, object] = json.loads(done.stdout)['cases']
    # A case runs after the same cases as in a whole run, never before.
    assert list(cases) == ['spamlib.to_int', 'spamlib.boom']
    # A case that raises is a result in a subset as well.
    assert cases['spamlib.boom'] == 'TypeError: spam is not eggs'


def test_case_option_leaves_the_accepted_entries_whole(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    # The entry of a case that is not measured again is still read and
    # checked against the whole workload, so every child prints the same.
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', THREE)
    done: subprocess.CompletedProcess[str] = run_runner(
        target, workload, 'memory', tmp_path, cases=('spamlib.boom',)
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)['accepted'] == {
        'spamlib.to_int': ['4.1.4', 'spam for eggs']
    }


def test_case_the_workload_does_not_define_ends_in_status_2(
    tmp_path: pathlib.Path, target: pathlib.Path
) -> None:
    workload: pathlib.Path = make_workload(tmp_path / 'benchmarks', THREE)
    done: subprocess.CompletedProcess[str] = run_runner(
        target,
        workload,
        'memory',
        tmp_path,
        cases=('spamlib.to_int', 'spamlib.fry [x]'),
    )
    assert done.returncode == 2
    assert done.stdout == ''
    assert "--case 'spamlib.fry [x]' is not a key of WORKLOAD" in done.stderr
    assert 'Traceback' not in done.stderr


def test_usage_names_the_case_option() -> None:
    assert '[--case KEY ...]' in perf_runner.USAGE
    assert '--case' in (perf_runner.__doc__ or '')
