"""Tests for the typing check of ``ppt check-compat``.

Run with ``uv run pytest tests/test_compat_typing.py``. The tests named
``test_real_*`` fetch the five type checkers with ``uvx`` and skip, with the
reason, when one cannot be fetched.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from python_project_tools import check_compat, compat_typing
from python_project_tools.compat_rules import Finding
from python_project_tools.compat_typing import (
    CONTROL,
    TYPED_USE,
    Checker,
    CheckerError,
    Diagnostic,
    Tree,
)
from python_project_tools.release_trees import Pair, Release, site_dirs

LABEL: str = 'typing 3.13'

# The samples below are real output, captured on 2026-12-21 from a file that
# uses a throwaway package named spamlib. Each one is cut down to a few
# diagnostics and its paths are moved to a fictional work directory, nothing
# else is edited.
MYPY_SAMPLE: str = r"""
{"file": "ppt_control.py", "line": 1, "column": 0, "end_line": 1, "end_column": 1, "message": "Cannot find implementation or library stub for module named \"nosuchmodule_ppt\"", "hint": "See https://mypy.readthedocs.io/en/stable/running_mypy.html#missing-imports", "code": "import-not-found", "severity": "error"}
{"file": "typed_use.py", "line": 12, "column": 13, "end_line": 12, "end_column": 28, "message": "Incompatible types in assignment (expression has type \"str\", variable has type \"int\")", "hint": null, "code": "assignment", "severity": "error"}
{"file": "typed_use.py", "line": 14, "column": 12, "end_line": 14, "end_column": 17, "message": "Revealed type is \"int\"", "hint": null, "code": "misc", "severity": "note"}
{"file": "typed_use.py", "line": 18, "column": 18, "end_line": 18, "end_column": 27, "message": "Argument 1 of \"fry\" is incompatible with supertype \"spamlib.Pan\"; supertype defines the argument type as \"int\"", "hint": "This violates the Liskov substitution principle\nSee https://mypy.readthedocs.io/en/stable/common_issues.html#incompatible-overrides", "code": "override", "severity": "error"}
"""  # noqa: E501

PYRIGHT_SAMPLE: str = r"""{
    "version": "1.1.414",
    "time": "1797893391812",
    "generalDiagnostics": [
        {
            "file": "/home/wolph/work/typing-3.13/pyright/new/ppt_control.py",
            "severity": "error",
            "message": "Import \"nosuchmodule_ppt\" could not be resolved",
            "range": {
                "start": {
                    "line": 0,
                    "character": 7
                },
                "end": {
                    "line": 0,
                    "character": 23
                }
            },
            "rule": "reportMissingImports"
        },
        {
            "file": "/home/wolph/work/typing-3.13/pyright/new/typed_use.py",
            "severity": "warning",
            "message": "Import \"typing_extensions\" could not be resolved from source",
            "range": {
                "start": {
                    "line": 3,
                    "character": 5
                },
                "end": {
                    "line": 3,
                    "character": 22
                }
            },
            "rule": "reportMissingModuleSource"
        },
        {
            "file": "/home/wolph/work/typing-3.13/pyright/new/typed_use.py",
            "severity": "error",
            "message": "Type \"str\" is not assignable to declared type \"int\"\n\u00a0\u00a0\"str\" is not assignable to \"int\"",
            "range": {
                "start": {
                    "line": 11,
                    "character": 13
                },
                "end": {
                    "line": 11,
                    "character": 28
                }
            },
            "rule": "reportAssignmentType"
        },
        {
            "file": "/home/wolph/work/typing-3.13/pyright/new/typed_use.py",
            "severity": "information",
            "message": "Type of \"count\" is \"int\"",
            "range": {
                "start": {
                    "line": 13,
                    "character": 12
                },
                "end": {
                    "line": 13,
                    "character": 17
                }
            }
        }
    ],
    "summary": {
        "filesAnalyzed": 2,
        "errorCount": 5,
        "warningCount": 1,
        "informationCount": 1,
        "timeInSec": 0.096
    }
}
"""  # noqa: E501

# basedpyright starts its JSON with an empty line.
BASEDPYRIGHT_SAMPLE: str = r"""
{
    "version": "1.40.2",
    "time": "1797893392222",
    "generalDiagnostics": [
        {
            "file": "/home/wolph/work/typing-3.13/basedpyright/new/typed_use.py",
            "severity": "error",
            "message": "The function \"boil\" is deprecated\n\u00a0\u00a0use cook",
            "range": {
                "start": {
                    "line": 12,
                    "character": 0
                },
                "end": {
                    "line": 12,
                    "character": 4
                }
            },
            "rule": "reportDeprecated"
        },
        {
            "file": "/home/wolph/work/typing-3.13/basedpyright/new/typed_use.py",
            "severity": "error",
            "message": "Method \"fry\" overrides class \"Pan\" in an incompatible manner\n\u00a0\u00a0Parameter 2 type mismatch: base parameter is type \"int\", override parameter is type \"str\"\n\u00a0\u00a0\u00a0\u00a0\"int\" is not assignable to \"str\"",
            "range": {
                "start": {
                    "line": 17,
                    "character": 8
                },
                "end": {
                    "line": 17,
                    "character": 11
                }
            },
            "rule": "reportIncompatibleMethodOverride"
        }
    ],
    "summary": {
        "filesAnalyzed": 2,
        "errorCount": 5,
        "warningCount": 1,
        "informationCount": 1,
        "timeInSec": 0.108
    }
}
"""  # noqa: E501

# The rules list of the driver is emptied here: it holds the full
# documentation of every rule that fired.
TY_SAMPLE: str = r"""{
  "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
  "runs": [
    {
      "results": [
        {
          "level": "error",
          "locations": [
            {
              "physicalLocation": {
                "artifactLocation": {
                  "uri": "file:///home/wolph/work/typing-3.13/ty/new/typed_use.py"
                },
                "region": {
                  "endColumn": 29,
                  "endLine": 12,
                  "startColumn": 14,
                  "startLine": 12
                }
              }
            }
          ],
          "message": {
            "text": "Object of type `str` is not assignable to `int`"
          },
          "ruleId": "invalid-assignment"
        },
        {
          "level": "warning",
          "locations": [
            {
              "physicalLocation": {
                "artifactLocation": {
                  "uri": "file:///home/wolph/work/typing-3.13/ty/new/typed_use.py"
                },
                "region": {
                  "endColumn": 5,
                  "endLine": 13,
                  "startColumn": 1,
                  "startLine": 13
                }
              }
            }
          ],
          "message": {
            "text": "The function `boil` is deprecated: use cook"
          },
          "ruleId": "deprecated"
        },
        {
          "level": "note",
          "locations": [
            {
              "physicalLocation": {
                "artifactLocation": {
                  "uri": "file:///home/wolph/work/typing-3.13/ty/new/typed_use.py"
                },
                "region": {
                  "endColumn": 18,
                  "endLine": 14,
                  "startColumn": 13,
                  "startLine": 14
                }
              }
            }
          ],
          "message": {
            "text": "Revealed type: `int`"
          },
          "ruleId": "revealed-type"
        },
        {
          "level": "error",
          "locations": [
            {
              "physicalLocation": {
                "artifactLocation": {
                  "uri": "file:///home/wolph/work/typing-3.13/ty/new/typed_use.py"
                },
                "region": {
                  "endColumn": 36,
                  "endLine": 18,
                  "startColumn": 9,
                  "startLine": 18
                }
              }
            }
          ],
          "message": {
            "text": "Invalid override of method `fry`: Definition is incompatible with `Pan.fry`"
          },
          "ruleId": "incompatible-method-override"
        }
      ],
      "tool": {
        "driver": {
          "informationUri": "https://github.com/astral-sh/ty",
          "name": "ty",
          "rules": [],
          "version": "1.5.0 (0942e1bcb 2026-12-17)"
        }
      }
    }
  ],
  "version": "2.1.0"
}"""  # noqa: E501

PYREFLY_SAMPLE: str = r"""{
  "errors": [
    {
      "line": 1,
      "column": 8,
      "stop_line": 1,
      "stop_column": 24,
      "path": "ppt_control.py",
      "code": -2,
      "name": "missing-import",
      "description": "Cannot find module `nosuchmodule_ppt`\n  Looked in these locations (from config in `/home/wolph/work/typing-3.13/pyrefly/new/pyrefly.toml`):\n  Search path override (from command line): [\"/home/wolph/work/new-3.13\"]\n  Import root (inferred from project layout): \"/home/wolph/work/typing-3.13/pyrefly/new\"\n  Site packages path queried from interpreter: [\"/home/wolph/work/venv-3.13/lib/python3.13/site-packages\"]",
      "concise_description": "Cannot find module `nosuchmodule_ppt`",
      "severity": "error"
    },
    {
      "line": 12,
      "column": 14,
      "stop_line": 12,
      "stop_column": 29,
      "path": "typed_use.py",
      "code": -2,
      "name": "bad-assignment",
      "description": "`str` is not assignable to `int`",
      "concise_description": "`str` is not assignable to `int`",
      "severity": "error"
    },
    {
      "line": 13,
      "column": 1,
      "stop_line": 13,
      "stop_column": 5,
      "path": "typed_use.py",
      "code": -2,
      "name": "deprecated",
      "description": "`boil` is deprecated\n  use cook",
      "concise_description": "`boil` is deprecated",
      "severity": "warn"
    },
    {
      "line": 14,
      "column": 12,
      "stop_line": 14,
      "stop_column": 19,
      "path": "typed_use.py",
      "code": -2,
      "name": "reveal-type",
      "description": "revealed type: int",
      "concise_description": "revealed type: int",
      "severity": "info"
    }
  ]
}"""  # noqa: E501

Row = tuple[str, int, str, str, str]


def rows(diagnostics: list[Diagnostic]) -> list[Row]:
    """Diagnostics as plain tuples, with the file cut down to its name."""
    # A path of this platform: on Windows the file of a SARIF result has
    # backslashes, and a Windows path splits on a slash as well.
    return [
        (
            pathlib.PurePath(d.file).name,
            d.line,
            d.severity,
            d.rule,
            d.message,
        )
        for d in diagnostics
    ]


def checker(name: str) -> Checker:
    """One of the five checkers, by name."""
    return next(c for c in compat_typing.CHECKERS if c.name == name)


def diag(
    line: int,
    rule: str,
    message: str = 'spam',
    severity: str = 'error',
    file: str = TYPED_USE,
) -> Diagnostic:
    """A diagnostic in the typed-use file unless another file is given."""
    return Diagnostic(file, line, severity, rule, message)


def compared(old: list[Diagnostic], new: list[Diagnostic]) -> list[Finding]:
    """The findings of mypy 2.5.0 on Python 3.13 for two sets of diagnostics."""  # noqa: E501
    return compat_typing.compare(
        'mypy', '2.5.0', LABEL, 'typed_use.py', old, new
    )


def counted(old: int, new: int) -> Finding:
    """The info finding that says how much each tree reported."""
    return Finding(
        'info',
        LABEL,
        'mypy',
        f'diagnostics: {old} on the old tree, {new} on the new tree '
        '(mypy 2.5.0)',
    )


def test_checkers_are_the_five_asked_for() -> None:
    assert [c.name for c in compat_typing.CHECKERS] == [
        'mypy',
        'pyright',
        'basedpyright',
        'ty',
        'pyrefly',
    ]


def test_new_error_is_a_break() -> None:
    message: str = 'Signature of "fry" incompatible with supertype "Pan"'
    assert compared([], [diag(12, 'override', message)]) == [
        Finding('break', LABEL, 'mypy typed_use.py:12 [override]', message),
        counted(0, 1),
    ]


def test_same_error_on_both_trees_is_not_a_finding() -> None:
    known: Diagnostic = diag(12, 'override')
    assert compared([known], [known]) == [counted(1, 1)]


def test_error_that_went_away_is_counted() -> None:
    assert compared([diag(12, 'override')], []) == [
        Finding(
            'info',
            LABEL,
            'mypy',
            '1 of the old diagnostics not reported on the new tree',
        ),
        counted(1, 0),
    ]


def test_same_rule_on_another_line_is_a_break() -> None:
    # One error on each tree: a count would call this unchanged.
    found: list[Finding] = compared(
        [diag(5, 'assignment')], [diag(9, 'assignment')]
    )
    assert found == [
        Finding('break', LABEL, 'mypy typed_use.py:9 [assignment]', 'spam'),
        Finding(
            'info',
            LABEL,
            'mypy',
            '1 of the old diagnostics not reported on the new tree',
        ),
        counted(1, 1),
    ]


def test_two_rules_on_one_line_are_told_apart() -> None:
    found: list[Finding] = compared(
        [diag(5, 'assignment')],
        [diag(5, 'assignment'), diag(5, 'override')],
    )
    assert found == [
        Finding('break', LABEL, 'mypy typed_use.py:5 [override]', 'spam'),
        counted(1, 2),
    ]


def test_changed_message_is_a_new_error() -> None:
    found: list[Finding] = compared(
        [diag(5, 'assignment', 'expected "int"')],
        [diag(5, 'assignment', 'expected "str"')],
    )
    assert [f.severity for f in found] == ['break', 'info', 'info']
    assert found[0].message == 'expected "str"'


def test_new_warning_is_a_warning() -> None:
    found: list[Finding] = compared(
        [], [diag(13, 'redundant-cast', severity='warning')]
    )
    assert found == [
        Finding(
            'warn', LABEL, 'mypy typed_use.py:13 [redundant-cast]', 'spam'
        ),
        counted(0, 1),
    ]


@pytest.mark.parametrize(
    ('name', 'rule', 'severity'),
    [
        ('pyright', 'reportDeprecated', 'error'),
        ('basedpyright', 'reportDeprecated', 'error'),
        ('ty', 'deprecated', 'error'),
        ('pyrefly', 'deprecated', 'error'),
        ('mypy', 'deprecated', 'error'),
        ('ty', 'deprecated', 'warning'),
    ],
)
def test_new_deprecation_is_a_warning_at_any_level(
    name: str, rule: str, severity: str
) -> None:
    message: str = 'The function "boil" is deprecated use cook'
    found: list[Finding] = compat_typing.compare(
        name,
        '1.0',
        LABEL,
        'typed_use.py',
        [],
        [diag(5, rule, message, severity)],
    )
    assert found[0] == Finding(
        'warn', LABEL, f'{name} typed_use.py:5 [{rule}]', message
    )
    assert [f.severity for f in found] == ['warn', 'info']


def test_deprecation_next_to_a_real_error_keeps_the_break() -> None:
    found: list[Finding] = compared(
        [], [diag(5, 'deprecated'), diag(5, 'assignment')]
    )
    assert [(f.severity, f.subject) for f in found[:2]] == [
        ('break', 'mypy typed_use.py:5 [assignment]'),
        ('warn', 'mypy typed_use.py:5 [deprecated]'),
    ]


def test_info_level_diagnostics_are_left_out() -> None:
    found: list[Finding] = compared(
        [], [diag(14, 'revealed-type', severity='info')]
    )
    assert found == [counted(0, 0)]


def test_diagnostic_printed_twice_on_both_trees_cancels_out() -> None:
    twice: list[Diagnostic] = [diag(13, 'override'), diag(13, 'override')]
    assert compared(twice, twice) == [counted(2, 2)]


def test_second_copy_of_an_old_diagnostic_is_a_break() -> None:
    # Same line, same rule, same message: only the count tells them apart.
    known: Diagnostic = diag(13, 'override')
    assert compared([known], [known, known]) == [
        Finding(
            'break',
            LABEL,
            'mypy typed_use.py:13 [override]',
            'spam (2 times on the new tree, 1 on the old tree)',
        ),
        counted(1, 2),
    ]


def test_new_diagnostic_printed_twice_is_one_finding() -> None:
    # check_compat merges findings that read the same, so the count goes
    # into the message instead of into a second line.
    twice: list[Diagnostic] = [diag(13, 'override'), diag(13, 'override')]
    assert compared([], twice) == [
        Finding(
            'break',
            LABEL,
            'mypy typed_use.py:13 [override]',
            'spam (2 times on the new tree, 0 on the old tree)',
        ),
        counted(0, 2),
    ]


def test_copies_that_went_away_are_counted() -> None:
    known: Diagnostic = diag(13, 'override')
    assert compared([known, known, known], [known]) == [
        Finding(
            'info',
            LABEL,
            'mypy',
            '2 of the old diagnostics not reported on the new tree',
        ),
        counted(3, 1),
    ]


def test_breaks_come_in_line_order() -> None:
    found: list[Finding] = compared(
        [], [diag(20, 'override'), diag(3, 'assignment')]
    )
    assert [f.subject for f in found[:2]] == [
        'mypy typed_use.py:3 [assignment]',
        'mypy typed_use.py:20 [override]',
    ]


def test_parse_mypy() -> None:
    assert rows(compat_typing.parse_mypy(MYPY_SAMPLE)) == [
        (
            'ppt_control.py',
            1,
            'error',
            'import-not-found',
            'Cannot find implementation or library stub for module named '
            '"nosuchmodule_ppt"',
        ),
        (
            'typed_use.py',
            12,
            'error',
            'assignment',
            'Incompatible types in assignment (expression has type "str", '
            'variable has type "int")',
        ),
        ('typed_use.py', 14, 'info', 'misc', 'Revealed type is "int"'),
        (
            'typed_use.py',
            18,
            'error',
            'override',
            'Argument 1 of "fry" is incompatible with supertype '
            '"spamlib.Pan"; supertype defines the argument type as "int"',
        ),
    ]


def test_parse_mypy_without_output_is_clean() -> None:
    assert compat_typing.parse_mypy('') == []


def test_parse_pyright() -> None:
    found: list[Diagnostic] = compat_typing.parse_pyright(PYRIGHT_SAMPLE)
    assert found[0].file == (
        '/home/wolph/work/typing-3.13/pyright/new/ppt_control.py'
    )
    assert rows(found) == [
        (
            'ppt_control.py',
            1,
            'error',
            'reportMissingImports',
            'Import "nosuchmodule_ppt" could not be resolved',
        ),
        (
            'typed_use.py',
            4,
            'warning',
            'reportMissingModuleSource',
            'Import "typing_extensions" could not be resolved from source',
        ),
        (
            'typed_use.py',
            12,
            'error',
            'reportAssignmentType',
            'Type "str" is not assignable to declared type "int" '
            '"str" is not assignable to "int"',
        ),
        ('typed_use.py', 14, 'info', '', 'Type of "count" is "int"'),
    ]


def test_parse_basedpyright() -> None:
    found: list[Diagnostic] = checker('basedpyright').parse(
        BASEDPYRIGHT_SAMPLE
    )
    assert rows(found) == [
        (
            'typed_use.py',
            13,
            'error',
            'reportDeprecated',
            'The function "boil" is deprecated use cook',
        ),
        (
            'typed_use.py',
            18,
            'error',
            'reportIncompatibleMethodOverride',
            'Method "fry" overrides class "Pan" in an incompatible manner '
            'Parameter 2 type mismatch: base parameter is type "int", '
            'override parameter is type "str" '
            '"int" is not assignable to "str"',
        ),
    ]


def test_parse_ty() -> None:
    assert rows(compat_typing.parse_ty(TY_SAMPLE)) == [
        (
            'typed_use.py',
            12,
            'error',
            'invalid-assignment',
            'Object of type `str` is not assignable to `int`',
        ),
        (
            'typed_use.py',
            13,
            'warning',
            'deprecated',
            'The function `boil` is deprecated: use cook',
        ),
        ('typed_use.py', 14, 'info', 'revealed-type', 'Revealed type: `int`'),
        (
            'typed_use.py',
            18,
            'error',
            'incompatible-method-override',
            'Invalid override of method `fry`: Definition is incompatible '
            'with `Pan.fry`',
        ),
    ]


def test_parse_pyrefly() -> None:
    assert rows(compat_typing.parse_pyrefly(PYREFLY_SAMPLE)) == [
        (
            'ppt_control.py',
            1,
            'error',
            'missing-import',
            'Cannot find module `nosuchmodule_ppt`',
        ),
        (
            'typed_use.py',
            12,
            'error',
            'bad-assignment',
            '`str` is not assignable to `int`',
        ),
        ('typed_use.py', 13, 'warning', 'deprecated', '`boil` is deprecated'),
        ('typed_use.py', 14, 'info', 'reveal-type', 'revealed type: int'),
    ]


@pytest.mark.parametrize(
    'name', ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly']
)
@pytest.mark.parametrize(
    'output',
    [
        'Traceback (most recent call last):',
        '{"spam": "eggs"}',
        '["spam"]',
        '{"generalDiagnostics": [{"spam": 1}], "errors": [{"spam": 1}], '
        '"runs": [{"results": [{"spam": 1}]}]}',
    ],
)
def test_output_in_another_shape_is_refused(name: str, output: str) -> None:
    with pytest.raises(CheckerError):
        checker(name).parse(output)


def test_unknown_severity_is_refused() -> None:
    line: str = json.dumps(
        {
            'file': 'typed_use.py',
            'line': 1,
            'message': 'spam',
            'code': 'misc',
            'severity': 'fatal',
        }
    )
    with pytest.raises(CheckerError, match='fatal'):
        compat_typing.parse_mypy(line)


# The typed_use fixture below has three lines, so the error that the check
# plants in its copy is on line 4.
PLANTED: int = 4


def control(*more: Diagnostic) -> list[Diagnostic]:
    """What a working checker reports on the control file of one package and on the planted line."""  # noqa: E501
    return [
        diag(1, 'import-not-found', 'no module', file=CONTROL),
        diag(4, 'assignment', 'not an int', file=CONTROL),
        diag(PLANTED, 'assignment', 'planted'),
        *more,
    ]


def test_control_source_imports_every_package() -> None:
    source: list[str] = compat_typing.control_source(
        ['spamlib', 'eggs']
    ).splitlines()
    assert source[0].startswith('import ')
    assert source[1:3] == ['import spamlib', 'import eggs']
    # The line numbers below are what proven() relies on.
    assert source[4].startswith('control: int = ')


def test_proven_returns_the_typed_use_diagnostics() -> None:
    wanted: Diagnostic = diag(12, 'override')
    elsewhere: Diagnostic = diag(
        7, 'assignment', file='/home/wolph/work/new-3.13/spamlib/__init__.py'
    )
    found: list[Diagnostic] = compat_typing.proven(
        control(wanted, elsewhere), ['spamlib'], 'new', PLANTED
    )
    # The planted line is not in the result, so it is in no count either.
    assert found == [wanted]


def test_missing_planted_error_is_not_proven() -> None:
    # The control file is fine here: the checker works, and still says
    # nothing about the typed-use copy.
    silenced: list[Diagnostic] = [d for d in control() if d.file != TYPED_USE]
    with pytest.raises(CheckerError, match=r'line 4 .*old tree'):
        compat_typing.proven(silenced, ['spamlib'], 'old', PLANTED)


def test_planted_error_on_another_line_is_not_proven() -> None:
    with pytest.raises(CheckerError, match='line 9 '):
        compat_typing.proven(control(), ['spamlib'], 'new', 9)


def test_planted_error_as_a_warning_is_not_proven() -> None:
    # A file that turns the rule down to a warning turns its breaks into
    # warnings as well.
    relaxed: list[Diagnostic] = [
        d for d in control() if d.file != TYPED_USE
    ] + [diag(PLANTED, 'assignment', 'planted', severity='warning')]
    with pytest.raises(CheckerError, match='line 4 '):
        compat_typing.proven(relaxed, ['spamlib'], 'new', PLANTED)


def test_every_diagnostic_on_the_planted_line_is_left_out() -> None:
    second: Diagnostic = diag(PLANTED, 'unknown-type', 'also here')
    assert (
        compat_typing.proven(control(second), ['spamlib'], 'new', PLANTED)
        == []
    )


@pytest.mark.parametrize(
    ('source', 'copy', 'line'),
    [
        (b'import spamlib\n', b'import spamlib\nPLANTED\n', 2),
        # No newline at the end: the planted error still gets its own line.
        (b'import spamlib', b'import spamlib\nPLANTED\n', 2),
        (
            b'import spamlib\r\nx = 1\r\n',
            b'import spamlib\r\nx = 1\r\nPLANTED\n',
            3,
        ),
        # A form feed is no line break to Python or to a checker.
        (
            b'import spamlib\n\x0c\nx = 1\n',
            b'import spamlib\n\x0c\nx = 1\nPLANTED\n',
            4,
        ),
        (b'', b'PLANTED\n', 1),
    ],
)
def test_planted_copy(source: bytes, copy: bytes, line: int) -> None:
    planted: bytes = compat_typing.PLANTED.encode()
    assert compat_typing.planted_copy(source) == (
        copy.replace(b'PLANTED', planted),
        line,
    )


def test_planted_line_is_a_type_error() -> None:
    assert compat_typing.PLANTED == 'ppt_planted_error: int = "spam"'


def test_checker_that_says_nothing_is_not_proven() -> None:
    with pytest.raises(CheckerError, match='control'):
        compat_typing.proven([], ['spamlib'], 'new', PLANTED)


def test_missing_control_error_is_not_proven() -> None:
    only_import: list[Diagnostic] = control()[:1]
    with pytest.raises(CheckerError, match='control error'):
        compat_typing.proven(only_import, ['spamlib'], 'old', PLANTED)


def test_unreported_missing_module_is_not_proven() -> None:
    only_error: list[Diagnostic] = control()[1:]
    with pytest.raises(CheckerError, match='unresolvable'):
        compat_typing.proven(only_error, ['spamlib'], 'old', PLANTED)


def test_unresolved_package_is_not_proven() -> None:
    unresolved: Diagnostic = diag(
        2, 'import-not-found', 'no module named "spamlib"', file=CONTROL
    )
    with pytest.raises(CheckerError, match=r'spamlib.*new tree'):
        compat_typing.proven(control(unresolved), ['spamlib'], 'new', PLANTED)


def test_second_package_is_checked_too() -> None:
    unresolved: Diagnostic = diag(
        3, 'import-untyped', 'no stubs for "eggs"', file=CONTROL
    )
    with pytest.raises(CheckerError, match='eggs'):
        compat_typing.proven(
            [
                diag(1, 'import-not-found', file=CONTROL),
                unresolved,
                diag(5, 'assignment', file=CONTROL),
            ],
            ['spamlib', 'eggs'],
            'old',
            PLANTED,
        )


def test_unresolved_import_on_the_old_tree_is_not_proven() -> None:
    unresolved: Diagnostic = diag(
        3, 'import-not-found', 'no module named "spamlib.extra"'
    )
    with pytest.raises(
        CheckerError, match=r'old tree, line 3.*spamlib\.extra'
    ):
        compat_typing.proven(control(unresolved), ['spamlib'], 'old', PLANTED)


def test_unresolved_import_on_the_new_tree_is_a_diagnostic() -> None:
    # The old run is proven first, so the import resolved there, and the
    # control imports resolve here: the module is gone from the new tree.
    unresolved: Diagnostic = diag(
        3, 'import-not-found', 'no module named "spamlib.extra"'
    )
    assert compat_typing.proven(
        control(unresolved), ['spamlib'], 'new', PLANTED
    ) == [unresolved]


@pytest.fixture
def pair(tmp_path: pathlib.Path) -> Pair:
    """Two empty trees that each hold a package named spamlib."""
    old: pathlib.Path = tmp_path / 'old-3.13'
    new: pathlib.Path = tmp_path / 'new-3.13'
    for target in (old, new):
        (target / 'spamlib').mkdir(parents=True)
    return Pair(tmp_path / 'venv-default' / 'bin' / 'python', '3.13', old, new)


@pytest.fixture
def typed_use(tmp_path: pathlib.Path) -> pathlib.Path:
    """A typed-use file under the name its maintainer gave it."""
    path: pathlib.Path = tmp_path / 'old_way.py'
    path.write_text('import spamlib\n\ncount: int = spamlib.cook(3)\n')
    return path


def tree(pair: Pair, run_dir: pathlib.Path, side: str = 'new') -> Tree:
    """The new tree of a pair, to be checked in run_dir."""
    target: pathlib.Path = pair.new if side == 'new' else pair.old
    return Tree(side, run_dir, target, pair.python, pair.version)


def test_normalise_takes_the_paths_out(
    pair: Pair, tmp_path: pathlib.Path
) -> None:
    run_dir: pathlib.Path = tmp_path / 'typing-3.13' / 'mypy' / 'new'
    raw: Diagnostic = Diagnostic(
        str(run_dir / TYPED_USE),
        5,
        'error',
        'missing-import',
        f'Looked in\n  {pair.new}\n  and "{run_dir}"',
    )
    assert compat_typing.normalise(raw, tree(pair, run_dir)) == Diagnostic(
        TYPED_USE,
        5,
        'error',
        'missing-import',
        'Looked in <package> and "<work>"',
    )


def test_normalise_knows_the_resolved_spelling(tmp_path: pathlib.Path) -> None:
    # mkdtemp on macOS gives /var/..., and a checker may print /private/var.
    real: pathlib.Path = tmp_path / 'real'
    (real / 'new-3.13').mkdir(parents=True)
    (real / 'run').mkdir()
    link: pathlib.Path = tmp_path / 'link'
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError as error:
        pytest.skip(f'cannot make a symbolic link here: {error}')
    checked: Tree = Tree(
        'new', link / 'run', link / 'new-3.13', link / 'python', '3.13'
    )
    resolved: pathlib.Path = real.resolve()
    raw: Diagnostic = Diagnostic(
        str(resolved / 'run' / TYPED_USE),
        5,
        'error',
        'override',
        f'defined in {resolved / "new-3.13" / "spamlib" / "__init__.py"}',
    )
    found: Diagnostic = compat_typing.normalise(raw, checked)
    assert found.file == TYPED_USE
    assert found.message == 'defined in <package>/spamlib/__init__.py'.replace(
        '/', os.sep
    )


def test_normalise_keeps_a_file_outside_the_run_directory(
    pair: Pair, tmp_path: pathlib.Path
) -> None:
    inside: str = str(pair.new / 'spamlib' / TYPED_USE)
    raw: Diagnostic = Diagnostic(inside, 5, 'error', 'override', 'spam')
    found: Diagnostic = compat_typing.normalise(
        raw, tree(pair, tmp_path / 'run')
    )
    assert found.file != TYPED_USE


@pytest.mark.parametrize(
    'name', ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly']
)
def test_every_checker_is_pointed_at_the_tree(
    name: str, pair: Pair, tmp_path: pathlib.Path
) -> None:
    checked: Tree = tree(pair, tmp_path / 'run')
    tool: Checker = checker(name)
    arguments: list[str] = tool.arguments(checked)
    told: str = ' '.join(
        [
            *arguments,
            tool.config(checked),
            *compat_typing.environment(checked).values(),
        ]
    )
    assert str(pair.new) in told or json.dumps(str(pair.new)) in told
    assert str(pair.python) in arguments
    assert '3.13' in arguments
    assert tool.config_name in arguments


def test_environment_keeps_the_user_config_out(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('MYPYPATH', '/home/wolph/elsewhere')
    monkeypatch.setenv('XDG_CONFIG_HOME', '/home/wolph/.config')
    # A checkout on PYTHONPATH is a second copy of the package under test.
    monkeypatch.setenv('PYTHONPATH', '/home/wolph/workspace/spamlib')
    run_dir: pathlib.Path = tmp_path / 'run'
    env: dict[str, str] = compat_typing.environment(tree(pair, run_dir))
    assert env['MYPYPATH'] == str(pair.new)
    assert pathlib.Path(env['XDG_CONFIG_HOME']).parent == run_dir
    # Not "not in env": a failure of that prints the whole environment.
    assert env.get('PYTHONPATH') is None
    assert env['PATH'] == os.environ['PATH']


def mypy_line(file: str, line: int, code: str, message: str = 'spam') -> str:
    """One diagnostic the way ``mypy --output json`` prints it."""
    return json.dumps(
        {
            'file': file,
            'line': line,
            'column': 0,
            'message': message,
            'hint': None,
            'code': code,
            'severity': 'error',
        }
    )


CONTROL_ONLY: str = '\n'.join(
    [
        mypy_line(CONTROL, 1, 'import-not-found'),
        mypy_line(CONTROL, 4, 'assignment'),
    ]
)
WORKING: str = (
    CONTROL_ONLY + '\n' + mypy_line(TYPED_USE, PLANTED, 'assignment')
)


def fake_mypy(
    monkeypatch: pytest.MonkeyPatch,
    old: str = WORKING,
    new: str = WORKING,
    status: int = 1,
    stderr: str = '',
) -> list[tuple[list[str], pathlib.Path]]:
    """Stand in for uvx: answer the version and print canned output per tree.

    Returns the list that collects every checker command with its directory.
    """
    calls: list[tuple[list[str], pathlib.Path]] = []

    def fake_run(
        cmd: list[str],
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 900,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[-1] == '--version':
            return subprocess.CompletedProcess(
                cmd, 0, 'mypy 2.5.0 (compiled: yes)\n', ''
            )
        assert cwd is not None
        assert env is not None
        calls.append((cmd, cwd))
        output: str = old if cwd.name == 'old' else new
        return subprocess.CompletedProcess(cmd, status, output, stderr)

    monkeypatch.setattr(compat_typing, 'run', fake_run)
    return calls


def mypy_findings(
    pair: Pair, typed_use: pathlib.Path, work: pathlib.Path
) -> list[Finding]:
    """Run the mypy check of a pair with whatever stands in for uvx."""
    return compat_typing.checker_findings(
        checker('mypy'), pair, ['spamlib'], typed_use, work
    )


def test_break_is_named_after_the_file_of_the_caller(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new: str = WORKING + '\n' + mypy_line(TYPED_USE, 3, 'assignment', 'str')
    fake_mypy(monkeypatch, new=new)
    assert mypy_findings(pair, typed_use, tmp_path / 'work') == [
        Finding('break', LABEL, 'mypy old_way.py:3 [assignment]', 'str'),
        counted(0, 1),
    ]


def test_checker_runs_in_a_fresh_directory_per_tree(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], pathlib.Path]] = fake_mypy(monkeypatch)
    work: pathlib.Path = tmp_path / 'work'
    source: str = typed_use.read_text()
    # The planted error is reported on both trees and is in neither count.
    assert mypy_findings(pair, typed_use, work) == [counted(0, 0)]
    assert [cwd for _, cwd in calls] == [
        work / 'typing-3.13' / 'mypy' / 'old',
        work / 'typing-3.13' / 'mypy' / 'new',
    ]
    for cmd, cwd in calls:
        # Both trees are checked with the one version that was found first.
        assert cmd[:3] == ['uvx', '--no-config', 'mypy@2.5.0']
        # The copy ends in the planted error, the file of the caller does not.
        assert (cwd / TYPED_USE).read_text() == (
            f'{source}{compat_typing.PLANTED}\n'
        )
        assert typed_use.read_text() == source
        assert 'import spamlib' in (cwd / CONTROL).read_text()
        assert sorted(p.name for p in cwd.iterdir()) == sorted(
            [CONTROL, TYPED_USE, 'mypy.ini', 'xdg-config']
        )


def test_checker_that_cannot_be_fetched_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 1, '', 'error: Failed to fetch\n  Caused by: dns error\n'
        )

    monkeypatch.setattr(compat_typing, 'run', offline)
    assert mypy_findings(pair, typed_use, tmp_path / 'work') == [
        Finding(
            'skip',
            LABEL,
            'mypy',
            'cannot be fetched: error: Failed to fetch | Caused by: dns error',
        )
    ]


def test_missing_uvx_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def absent(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, 'No such file or directory', 'uvx')

    monkeypatch.setattr(compat_typing, 'run', absent)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'uvx' in found[0].message


def test_timeout_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hangs(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[-1] == '--version':
            return subprocess.CompletedProcess(cmd, 0, 'mypy 2.5.0\n', '')
        raise subprocess.TimeoutExpired(cmd, 600)

    monkeypatch.setattr(compat_typing, 'run', hangs)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'timed out' in found[0].message


def test_crash_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mypy(
        monkeypatch,
        old='',
        status=2,
        stderr='usage: mypy\nmypy: error: Python 3.9 is not supported\n',
    )
    assert mypy_findings(pair, typed_use, tmp_path / 'work') == [
        Finding(
            'skip',
            LABEL,
            'mypy',
            'exit status 2 on the old tree: usage: mypy | '
            'mypy: error: Python 3.9 is not supported',
        )
    ]


def test_crash_without_output_says_so(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mypy(monkeypatch, old='', status=-9)
    assert mypy_findings(pair, typed_use, tmp_path / 'work') == [
        Finding(
            'skip',
            LABEL,
            'mypy',
            'exit status -9 on the old tree: (no output)',
        )
    ]


def test_tail_of_nothing_says_so() -> None:
    assert compat_typing.tail('') == '(no output)'
    assert compat_typing.tail(' \n\n') == '(no output)'
    assert compat_typing.tail('spam\n\neggs\n') == 'spam | eggs'


def test_fetch_that_fails_without_output_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def silent(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, '', '')

    monkeypatch.setattr(compat_typing, 'run', silent)
    with pytest.raises(CheckerError, match=r'fetched: \(no output\)$'):
        compat_typing.checker_version('mypy')


def test_silenced_typed_use_file_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The checker works, which the control file shows, and reports nothing
    # in the typed-use copy on either tree: what a first line that tells
    # the checker to ignore the file does. Without the planted error this
    # is "0 and 0".
    fake_mypy(monkeypatch, old=CONTROL_ONLY, new=CONTROL_ONLY)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'line 4 ' in found[0].message
    assert 'old tree' in found[0].message


def test_typed_use_file_silenced_on_the_new_tree_only_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mypy(monkeypatch, new=CONTROL_ONLY)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'new tree' in found[0].message


def test_import_that_only_the_new_tree_cannot_resolve_is_a_break(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message: str = 'no module named "spamlib.extra"'
    gone: str = mypy_line(TYPED_USE, 1, 'import-not-found', message)
    fake_mypy(monkeypatch, new=WORKING + '\n' + gone)
    assert mypy_findings(pair, typed_use, tmp_path / 'work') == [
        Finding(
            'break', LABEL, 'mypy old_way.py:1 [import-not-found]', message
        ),
        counted(0, 1),
    ]


def test_import_that_the_old_tree_cannot_resolve_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unresolved on both trees: the import was never part of the release,
    # so nothing shows that the checker saw what the file means.
    gone: str = mypy_line(TYPED_USE, 1, 'import-not-found', 'no "requests"')
    both: str = WORKING + '\n' + gone
    fake_mypy(monkeypatch, old=both, new=both)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'old tree, line 1' in found[0].message


@pytest.mark.parametrize(
    'error',
    [
        UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte'),
        ValueError('embedded null byte'),
    ],
    ids=['decode', 'value'],
)
def test_unexpected_error_in_a_run_is_a_skip(
    error: Exception,
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def breaks(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[-1] == '--version':
            return subprocess.CompletedProcess(cmd, 0, 'mypy 2.5.0\n', '')
        raise error

    monkeypatch.setattr(compat_typing, 'run', breaks)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.source, f.subject) for f in found] == [
        ('skip', LABEL, 'mypy')
    ]
    assert type(error).__name__ in found[0].message
    assert str(error) in found[0].message


def test_work_directory_that_cannot_be_made_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(compat_typing, 'run', never_run)
    work: pathlib.Path = tmp_path / 'work'
    # A second run in the same work directory finds the first one's files.
    (work / 'typing-3.13' / 'mypy').mkdir(parents=True)
    found: list[Finding] = mypy_findings(pair, typed_use, work)
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'FileExistsError' in found[0].message


def test_typed_use_file_that_went_away_is_a_skip(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_mypy(monkeypatch)
    found: list[Finding] = mypy_findings(
        pair, tmp_path / 'gone.py', tmp_path / 'work'
    )
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'FileNotFoundError' in found[0].message
    assert 'gone.py' in found[0].message


def test_error_in_one_checker_leaves_the_other_four(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        cmd: list[str],
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 900,
    ) -> subprocess.CompletedProcess[str]:
        name: str = cmd[2].split('@')[0]
        if cmd[-1] == '--version':
            return subprocess.CompletedProcess(cmd, 0, f'{name} 1.0\n', '')
        if name == 'pyright':
            raise UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid byte')
        # mypy output: a result for mypy, unreadable for the other two.
        return subprocess.CompletedProcess(cmd, 1, WORKING, '')

    monkeypatch.setattr(compat_typing, 'run', fake_run)
    work: pathlib.Path = tmp_path / 'work'
    # An error outside the checker's own process: its directory is taken.
    (work / 'typing-3.13' / 'ty').mkdir(parents=True)
    found: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], typed_use, work
    )
    assert [(f.severity, f.subject) for f in found] == [
        ('info', 'mypy'),
        ('skip', 'pyright'),
        ('skip', 'basedpyright'),
        ('skip', 'ty'),
        ('skip', 'pyrefly'),
    ]
    reasons: dict[str, str] = {f.subject: f.message for f in found}
    assert reasons['mypy'] == (
        'diagnostics: 0 on the old tree, 0 on the new tree (mypy 1.0)'
    )
    assert reasons['pyright'].startswith('could not run: UnicodeDecodeError: ')
    assert reasons['ty'].startswith('could not run: FileExistsError: ')
    assert 'cannot be read' in reasons['basedpyright']


def test_unparseable_output_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mypy(monkeypatch, new='typed_use.py:3: error: spam  [assignment]')
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'new tree' in found[0].message
    assert 'cannot be read' in found[0].message


def test_unresolved_import_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unresolved: str = mypy_line(
        CONTROL, 2, 'import-not-found', 'no module named "spamlib"'
    )
    # An unresolved package makes its names Any, which hides every error:
    # the new tree reports nothing in the typed-use file here.
    fake_mypy(
        monkeypatch,
        old=WORKING + '\n' + mypy_line(TYPED_USE, 3, 'assignment'),
        new=WORKING + '\n' + unresolved,
    )
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]
    assert 'spamlib' in found[0].message


def test_silent_checker_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exit status 0 and no output is what a clean run looks like, and also
    # what a checker that left the directory out looks like.
    fake_mypy(monkeypatch, old='', new='', status=0)
    found: list[Finding] = mypy_findings(pair, typed_use, tmp_path / 'work')
    assert [(f.severity, f.subject) for f in found] == [('skip', 'mypy')]


@pytest.mark.parametrize(
    ('output', 'version'),
    [
        ('mypy 2.5.0 (compiled: yes)\n', '2.5.0'),
        ('pyright 1.1.414\n', '1.1.414'),
        ('basedpyright 1.40.2\nbased on pyright 1.1.414\n', '1.40.2'),
        ('ty 1.5.0 (0942e1bcb 2026-12-17)\n', '1.5.0'),
        ('pyrefly 1.5.3\n', '1.5.3'),
    ],
)
def test_checker_version(
    output: str, version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answers(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert cmd == ['uvx', '--no-config', output.split()[0], '--version']
        return subprocess.CompletedProcess(cmd, 0, output, '')

    monkeypatch.setattr(compat_typing, 'run', answers)
    assert compat_typing.checker_version(output.split()[0]) == version


def test_checker_version_that_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answers(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, 'spam and eggs\n', '')

    monkeypatch.setattr(compat_typing, 'run', answers)
    with pytest.raises(CheckerError, match='version'):
        compat_typing.checker_version('mypy')


def never_run(cmd: list[str], **kwargs: object) -> None:
    """Fail the test when a command is started."""
    raise AssertionError(f'unexpected command: {cmd}')


def test_no_typed_use_file_is_a_skip(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_typing, 'run', never_run)
    assert compat_typing.typing_findings(
        pair, ['spamlib'], None, tmp_path / 'work'
    ) == [Finding('skip', 'typing', 'typed use', 'no --typed-use file given')]


def test_tree_without_the_package_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without the package in the tree a checker falls back on whatever copy
    # the venv holds, and compares that copy with itself.
    monkeypatch.setattr(compat_typing, 'run', never_run)
    (pair.new / 'spamlib').rmdir()
    found: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], typed_use, tmp_path / 'work'
    )
    assert [(f.severity, f.source, f.subject) for f in found] == [
        ('skip', LABEL, 'typed use')
    ]
    assert 'new tree' in found[0].message


def test_copy_in_the_venv_is_a_skip(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def nothing(*args: object) -> list[Finding]:
        return []

    monkeypatch.setattr(compat_typing, 'checker_findings', nothing)
    work: pathlib.Path = tmp_path / 'work'
    assert (
        compat_typing.typing_findings(pair, ['spamlib'], typed_use, work) == []
    )
    site: pathlib.Path = (
        pair.python.parent.parent / 'lib' / 'python3.13' / 'site-packages'
    )
    (site / 'spamlib').mkdir(parents=True)
    assert compat_typing.typing_findings(
        pair, ['spamlib'], typed_use, work
    ) == [
        Finding(
            'skip',
            LABEL,
            'typed use',
            'the venv holds its own copy of spamlib, so the result relies '
            'on every checker searching the tree first',
        )
    ]


def test_copy_in_the_venv_is_reported_next_to_the_checkers(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ran(tool: Checker, *args: object) -> list[Finding]:
        return [Finding('info', LABEL, tool.name, 'ran')]

    monkeypatch.setattr(compat_typing, 'checker_findings', ran)
    site: pathlib.Path = (
        pair.python.parent.parent / 'lib' / 'python3.13' / 'site-packages'
    )
    (site / 'spamlib').mkdir(parents=True)
    found: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], typed_use, tmp_path / 'work'
    )
    assert [(f.severity, f.subject) for f in found] == [
        ('skip', 'typed use'),
        ('info', 'mypy'),
        ('info', 'pyright'),
        ('info', 'basedpyright'),
        ('info', 'ty'),
        ('info', 'pyrefly'),
    ]


def test_single_module_counts_as_the_package(tmp_path: pathlib.Path) -> None:
    (tmp_path / 'spam.py').write_text('')
    (tmp_path / 'eggs').mkdir()
    assert compat_typing.present(tmp_path, ['spam', 'eggs', 'ham']) == [
        'spam',
        'eggs',
    ]


def test_typing_findings_asks_every_checker(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_findings(
        tool: Checker,
        pair: Pair,
        names: list[str],
        typed_use: pathlib.Path,
        work: pathlib.Path,
    ) -> list[Finding]:
        return [Finding('info', LABEL, tool.name, 'ran')]

    monkeypatch.setattr(compat_typing, 'checker_findings', fake_findings)
    found: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], typed_use, tmp_path / 'work'
    )
    assert [f.subject for f in found] == [
        'mypy',
        'pyright',
        'basedpyright',
        'ty',
        'pyrefly',
    ]


def test_parse_args_takes_a_typed_use_file(typed_use: pathlib.Path) -> None:
    args: argparse.Namespace = check_compat.parse_args(
        ['--against', '1.0', '--typed-use', str(typed_use)]
    )
    assert args.typed_use == typed_use.resolve()


def test_parse_args_without_a_typed_use_file() -> None:
    args: argparse.Namespace = check_compat.parse_args(
        ['--against', '1.0', '--skip', 'typing']
    )
    assert args.typed_use is None
    assert args.skip == 'typing'


def test_parse_args_refuses_a_typed_use_file_that_is_not_there(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        check_compat.parse_args(
            ['--against', '1.0', '--typed-use', str(tmp_path / 'nothing.py')]
        )
    assert stopped.value.code == 2
    assert 'nothing.py' in capsys.readouterr().err


def test_skip_help_names_typing(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        check_compat.parse_args(['--help'])
    assert 'api,tests,metadata,griffe,typing' in capsys.readouterr().out


def per_python(
    pair: Pair,
    skip: set[str],
    typed_use: pathlib.Path | None,
    work: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> list[Finding]:
    """Run per_python on a pair that is already installed."""

    def installed(*args: object) -> Pair:
        return pair

    monkeypatch.setattr(check_compat, 'install_pair', installed)
    wheel: pathlib.Path = work / 'spamlib-1.0-py3-none-any.whl'
    return check_compat.per_python(
        work,
        None,
        Release(wheel, work, 'a test'),
        wheel,
        ['spamlib'],
        skip,
        work,
        None,
        typed_use,
    )


def test_per_python_runs_the_typing_check(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert per_python(pair, {'api', 'tests'}, None, tmp_path, monkeypatch) == [
        Finding('skip', 'typing', 'typed use', 'no --typed-use file given')
    ]


def test_per_python_passes_the_typed_use_file_on(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []

    def fake_findings(*args: object) -> list[Finding]:
        seen.extend(args)
        return []

    monkeypatch.setattr(compat_typing, 'typing_findings', fake_findings)
    assert (
        per_python(pair, {'api', 'tests'}, typed_use, tmp_path, monkeypatch)
        == []
    )
    assert seen == [pair, ['spamlib'], typed_use, tmp_path]


def test_per_python_skips_the_typing_check_when_asked(
    pair: Pair,
    typed_use: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(compat_typing, 'run', never_run)
    assert (
        per_python(
            pair, {'api', 'tests', 'typing'}, typed_use, tmp_path, monkeypatch
        )
        == []
    )


def test_two_pythons_merge_into_one_line() -> None:
    found: list[Finding] = [
        Finding('break', f'typing {version}', 'mypy use.py:5 [override]', 'x')
        for version in ('3.10', '3.14')
    ]
    assert check_compat.merge_versions(found) == [
        Finding('break', 'typing 3.10,3.14', 'mypy use.py:5 [override]', 'x')
    ]


OLD_PACKAGE: str = """\
def cook(minutes: int) -> int:
    return minutes


def boil() -> int:
    return 1


class Pan:
    def fry(self, eggs: int) -> int:
        return eggs
"""

# typing_extensions is not in the venv. All five checkers carry its stubs,
# and nothing here is imported at runtime.
NEW_PACKAGE: str = """\
from typing_extensions import deprecated


def cook(minutes: int) -> str:
    return str(minutes)


@deprecated('use cook')
def boil() -> int:
    return 1


class Pan:
    def fry(self, eggs: int, oil: bool) -> int:
        return eggs
"""

# A copy in the venv that neither tree may be mistaken for. A checker that
# reads it reports bytes for the assignment below, on both trees, no error
# at all for the override and no deprecation.
DECOY_PACKAGE: str = """\
def cook(minutes: int) -> bytes:
    return b''


def boil() -> int:
    return 1


class Pan:
    def fry(self, eggs: int) -> int:
        return eggs
"""

# The maintainer's way to change behaviour: the old call keeps working and
# the new release marks it deprecated.
DEPRECATED_USE: str = """\
from __future__ import annotations

import spamlib

print(spamlib.boil())
"""

RETURN_USE: str = """\
from __future__ import annotations

import spamlib

count: int = spamlib.cook(3)
print(count)
"""

# The portalocker case: a typed subclass that overrides a method with the
# signature of the last release.
OVERRIDE_USE: str = """\
from __future__ import annotations

import spamlib


class MyPan(spamlib.Pan):
    def fry(self, eggs: int) -> int:
        return eggs + 1
"""

# What the first line of a file can do to a checker: the comment that the
# typing specification gives every checker, and the two that one checker
# reads as "report nothing in this file".
IGNORED_USE: str = '# type: ignore\n' + RETURN_USE
MYPY_IGNORED_USE: str = '# mypy: ignore-errors\n' + RETURN_USE
PYREFLY_IGNORED_USE: str = '# pyrefly: ignore-errors\n' + RETURN_USE

# A module that the old tree has and the new tree removed.
EXTRA_MODULE: str = 'thing: int = 1\n'

SUBMODULE_USE: str = """\
from __future__ import annotations

from spamlib.extra import thing

print(thing)
"""

VERSION_USE: str = """\
import sys

if sys.version_info >= (3, 12):
    count: int = 'spam'
"""


def write_package(root: pathlib.Path, source: str) -> None:
    """A typed package named spamlib under root."""
    package: pathlib.Path = root / 'spamlib'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(source)
    (package / 'py.typed').write_text('')


@pytest.fixture(scope='module')
def real_pair(tmp_path_factory: pytest.TempPathFactory) -> Pair:
    """Two real trees and a venv that holds a third copy of the package."""
    if sys.platform == 'win32':
        pytest.skip('check-compat builds a venv with a POSIX layout')
    if shutil.which('uv') is None or shutil.which('uvx') is None:
        pytest.skip('uv is not installed')
    work: pathlib.Path = tmp_path_factory.mktemp('trees')
    version: str = f'{sys.version_info[0]}.{sys.version_info[1]}'
    old: pathlib.Path = work / f'old-{version}'
    new: pathlib.Path = work / f'new-{version}'
    write_package(old, OLD_PACKAGE)
    (old / 'spamlib' / 'extra.py').write_text(EXTRA_MODULE)
    write_package(new, NEW_PACKAGE)
    venv: pathlib.Path = work / 'venv-default'
    subprocess.run(
        ['uv', 'venv', '--quiet', '--python', sys.executable, str(venv)],
        check=True,
        capture_output=True,
        text=True,
    )
    python: pathlib.Path = venv / 'bin' / 'python'
    write_package(site_dirs(python)[0], DECOY_PACKAGE)
    return Pair(python, version, old, new)


def fetched(name: str) -> str:
    """The version of a checker, or a skip when it cannot be fetched."""
    try:
        return compat_typing.checker_version(name)
    except CheckerError as error:
        pytest.skip(f'{name} {error}')


def use_file(directory: pathlib.Path, source: str) -> pathlib.Path:
    """Write a typed-use file."""
    path: pathlib.Path = directory / 'typed_use.py'
    path.write_text(source)
    return path


@pytest.mark.parametrize(
    'name', ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly']
)
@pytest.mark.parametrize(
    ('source', 'line', 'word'),
    [(RETURN_USE, 5, 'str'), (OVERRIDE_USE, 7, 'fry')],
    ids=['return', 'override'],
)
def test_real_checker_reports_the_new_error_and_only_it(
    name: str,
    source: str,
    line: int,
    word: str,
    real_pair: Pair,
    tmp_path: pathlib.Path,
) -> None:
    version: str = fetched(name)
    found: list[Finding] = compat_typing.checker_findings(
        checker(name),
        real_pair,
        ['spamlib'],
        use_file(tmp_path, source),
        tmp_path / 'work',
    )
    label: str = f'typing {real_pair.version}'
    assert [(f.severity, f.source) for f in found] == [
        ('break', label),
        ('info', label),
    ], found
    assert found[0].subject.startswith(f'{name} typed_use.py:{line} [')
    # The word is in what the new tree gets and not in what the decoy gets.
    assert word in found[0].message
    assert found[1] == Finding(
        'info',
        label,
        name,
        f'diagnostics: 0 on the old tree, 1 on the new tree ({name} {version})',  # noqa: E501
    )


@pytest.mark.parametrize(
    'name', ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly']
)
def test_real_checker_gets_the_python_version(
    name: str, real_pair: Pair, tmp_path: pathlib.Path
) -> None:
    version: str = fetched(name)
    typed_use: pathlib.Path = use_file(tmp_path, VERSION_USE)
    lines: dict[str, list[int]] = {}
    for python_version in ('3.11', '3.12'):
        checked: Tree = Tree(
            'old',
            tmp_path / python_version,
            real_pair.old,
            real_pair.python,
            python_version,
        )
        found: list[Diagnostic] = compat_typing.run_checker(
            checker(name), version, checked, typed_use, ['spamlib']
        )
        lines[python_version] = [d.line for d in found]
    assert lines == {'3.11': [], '3.12': [4]}


@pytest.mark.parametrize(
    ('name', 'severities'),
    [
        # mypy only reports a deprecation when its error code is enabled.
        ('mypy', ['info']),
        # Strict mode makes it an error for these two.
        ('pyright', ['warn', 'info']),
        ('basedpyright', ['warn', 'info']),
        ('ty', ['warn', 'info']),
        ('pyrefly', ['warn', 'info']),
    ],
)
def test_real_deprecation_is_a_warning_and_no_break(
    name: str,
    severities: list[str],
    real_pair: Pair,
    tmp_path: pathlib.Path,
) -> None:
    fetched(name)
    found: list[Finding] = compat_typing.checker_findings(
        checker(name),
        real_pair,
        ['spamlib'],
        use_file(tmp_path, DEPRECATED_USE),
        tmp_path / 'work',
    )
    assert [f.severity for f in found] == severities, found
    if name != 'mypy':
        assert found[0].subject.startswith(f'{name} typed_use.py:5 [')
        assert 'deprecated' in found[0].message


@pytest.mark.parametrize(
    ('name', 'source', 'severities'),
    [
        # Four of the five report nothing in a file that opens this way,
        # on either tree, while the control file is still checked.
        ('mypy', IGNORED_USE, ['skip']),
        ('pyright', IGNORED_USE, ['skip']),
        ('basedpyright', IGNORED_USE, ['skip']),
        ('ty', IGNORED_USE, ['skip']),
        # pyrefly 1.5.3 reads the comment as one for the line below it,
        # which holds no error here, so it still finds the break.
        ('pyrefly', IGNORED_USE, ['break', 'info']),
        ('mypy', MYPY_IGNORED_USE, ['skip']),
        ('pyrefly', PYREFLY_IGNORED_USE, ['skip']),
    ],
    ids=[
        'mypy',
        'pyright',
        'basedpyright',
        'ty',
        'pyrefly',
        'mypy-ignore-errors',
        'pyrefly-ignore-errors',
    ],
)
def test_real_silenced_typed_use_file_never_reads_as_clean(
    name: str,
    source: str,
    severities: list[str],
    real_pair: Pair,
    tmp_path: pathlib.Path,
) -> None:
    fetched(name)
    found: list[Finding] = compat_typing.checker_findings(
        checker(name),
        real_pair,
        ['spamlib'],
        use_file(tmp_path, source),
        tmp_path / 'work',
    )
    assert [f.severity for f in found] == severities, found
    if severities == ['skip']:
        # Seven lines in the file, so the planted error is on line 8.
        assert 'line 8 ' in found[0].message
        assert 'old tree' in found[0].message
    else:
        assert found[0].subject.startswith(f'{name} typed_use.py:6 [')
        assert 'str' in found[0].message


@pytest.mark.parametrize(
    'name', ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly']
)
def test_real_removed_module_is_a_break(
    name: str, real_pair: Pair, tmp_path: pathlib.Path
) -> None:
    fetched(name)
    found: list[Finding] = compat_typing.checker_findings(
        checker(name),
        real_pair,
        ['spamlib'],
        use_file(tmp_path, SUBMODULE_USE),
        tmp_path / 'work',
    )
    # A strict checker adds what follows from the import, such as a name
    # of unknown type. Each of those is a break as well.
    assert {f.severity for f in found[:-1]} == {'break'}, found
    assert found[0].subject.startswith(f'{name} typed_use.py:3 [')
    assert any('spamlib.extra' in f.message for f in found[:-1])
    assert found[-1].severity == 'info'
    assert 'diagnostics: 0 on the old tree, ' in found[-1].message


BASIC_OVERRIDE_USE: str = '# pyright: basic\n' + OVERRIDE_USE


@pytest.mark.parametrize('name', ['pyright', 'basedpyright'])
def test_real_basic_mode_hides_the_override_from_the_planted_error(
    name: str, real_pair: Pair, tmp_path: pathlib.Path
) -> None:
    # Why a checker that reads a comment is skipped before it starts: basic
    # mode switches the override rule off and still reports the planted
    # error, so the run of one checker counts and finds nothing. When this
    # test fails because the checker reports the break, the checker changed
    # what basic mode means, and the test can go.
    version: str = fetched(name)
    found: list[Finding] = compat_typing.checker_findings(
        checker(name),
        real_pair,
        ['spamlib'],
        use_file(tmp_path, BASIC_OVERRIDE_USE),
        tmp_path / 'work',
    )
    assert [f.message for f in found] == [
        f'diagnostics: 0 on the old tree, 0 on the new tree ({name} {version})'
    ]


def commented(comment: str) -> str:
    """RETURN_USE with a comment behind the line that breaks."""
    return RETURN_USE.replace(
        'spamlib.cook(3)\n', f'spamlib.cook(3)  {comment}\n'
    )


@pytest.mark.parametrize(
    ('source', 'quoted', 'skipped'),
    [
        # The case of the maintainer: one checker family is told to be more
        # lenient, and the other three still find the override.
        (
            BASIC_OVERRIDE_USE,
            'line 1 "# pyright: basic"',
            ['pyright', 'basedpyright'],
        ),
        # All five honour the comment of the typing specification: four
        # for the whole file, pyrefly for the line below it.
        (
            IGNORED_USE,
            'line 1 "# type: ignore"',
            ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly'],
        ),
        (
            commented('# type: ignore'),
            'line 5 "# type: ignore"',
            ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly'],
        ),
        # ty leaves a comment with codes alone when none of them names ty,
        # also when the code is the name of its own rule.
        (
            commented('# type: ignore[assignment]'),
            'line 5 "# type: ignore[assignment]"',
            ['mypy', 'pyright', 'basedpyright', 'pyrefly'],
        ),
        (
            commented('# type: ignore[invalid-assignment]'),
            'line 5 "# type: ignore[invalid-assignment]"',
            ['mypy', 'pyright', 'basedpyright', 'pyrefly'],
        ),
        (MYPY_IGNORED_USE, 'line 1 "# mypy: ignore-errors"', ['mypy']),
        (
            commented('# pyright: ignore[reportAssignmentType]'),
            'line 5 "# pyright: ignore[reportAssignmentType]"',
            ['pyright', 'basedpyright'],
        ),
        # Neither of the two reads this one in the versions measured. The
        # comment names basedpyright, so that one is skipped all the same.
        (
            commented('# basedpyright: ignore[reportAssignmentType]'),
            'line 5 "# basedpyright: ignore[reportAssignmentType]"',
            ['basedpyright'],
        ),
        (
            PYREFLY_IGNORED_USE,
            'line 1 "# pyrefly: ignore-errors"',
            ['pyrefly'],
        ),
        (
            commented('# pyrefly: ignore[bad-assignment]'),
            'line 5 "# pyrefly: ignore[bad-assignment]"',
            ['pyrefly'],
        ),
        (
            commented('# ty: ignore[invalid-assignment]'),
            'line 5 "# ty: ignore[invalid-assignment]"',
            ['ty'],
        ),
    ],
    ids=[
        'pyright-basic',
        'type-ignore-first-line',
        'type-ignore',
        'type-ignore-mypy-code',
        'type-ignore-ty-rule',
        'mypy-ignore-errors',
        'pyright-ignore',
        'basedpyright-ignore',
        'pyrefly-ignore-errors',
        'pyrefly-ignore',
        'ty-ignore',
    ],
)
def test_real_steering_comment_skips_only_the_checkers_that_read_it(
    source: str,
    quoted: str,
    skipped: list[str],
    real_pair: Pair,
    tmp_path: pathlib.Path,
) -> None:
    # The side that fails without a sound: a checker that is not skipped
    # and does read the comment reports no break here.
    for tool in compat_typing.CHECKERS:
        fetched(tool.name)
    found: list[Finding] = compat_typing.typing_findings(
        real_pair, ['spamlib'], use_file(tmp_path, source), tmp_path / 'work'
    )
    label: str = f'typing {real_pair.version}'
    # The skip about the decoy that real_pair puts in the venv is left out.
    skips: list[Finding] = [
        f for f in found if f.severity == 'skip' and f.subject != 'typed use'
    ]
    assert [(f.source, f.subject) for f in skips] == [
        (label, name) for name in skipped
    ], found
    for skip in skips:
        assert skip.message == (
            f'typed_use.py tells {skip.subject} what to ignore or how to '
            f'check, which hides a break on both trees: {quoted}'
        )
    assert [
        f.subject.split(' ')[0] for f in found if f.severity == 'break'
    ] == [
        tool.name
        for tool in compat_typing.CHECKERS
        if tool.name not in skipped
    ], found


def test_real_ty_does_not_read_the_user_configuration(
    real_pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched('ty')
    config: pathlib.Path = tmp_path / 'config' / 'ty' / 'ty.toml'
    config.parent.mkdir(parents=True)
    # With this file in force ty reports neither the break nor the control
    # error. ty 1.5.0 reads it even when --config-file names another file.
    config.write_text('[rules]\ninvalid-assignment = "ignore"\n')
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    found: list[Finding] = compat_typing.checker_findings(
        checker('ty'),
        real_pair,
        ['spamlib'],
        use_file(tmp_path, RETURN_USE),
        tmp_path / 'work',
    )
    assert [f.severity for f in found] == ['break', 'info'], found


def test_real_run_of_all_five(real_pair: Pair, tmp_path: pathlib.Path) -> None:
    for tool in compat_typing.CHECKERS:
        fetched(tool.name)
    found: list[Finding] = compat_typing.typing_findings(
        real_pair,
        ['spamlib'],
        use_file(tmp_path, RETURN_USE),
        tmp_path / 'work',
    )
    assert [
        f.subject.split(' [')[0] for f in found if f.severity == 'break'
    ] == [f'{tool.name} typed_use.py:5' for tool in compat_typing.CHECKERS]
    # The skip is about the decoy that real_pair puts in the venv.
    assert [
        (f.severity, f.subject) for f in found if f.severity == 'skip'
    ] == [('skip', 'typed use')]
    assert {f.severity for f in found} == {'break', 'info', 'skip'}


@pytest.mark.parametrize(
    ('source', 'expected'),
    [
        ('import spamlib\n', True),
        ('import os, spamlib.extra as extra\n', True),
        ('from spamlib import boil\n', True),
        ('from spamlib.extra import fry\n', True),
        ('def cook() -> None:\n    import spamlib\n', True),
        ('import os\nvalue: int = 1\n', False),
        ('from . import spamlib\n', False),
        ('import spamlibrary\n', False),
        ('', False),
    ],
)
def test_imports_package(source: str, expected: bool) -> None:
    assert compat_typing.imports_package(source, ['spamlib']) is expected


def test_typed_use_that_never_imports_the_package_is_a_skip(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_typing, 'run', never_run)
    lonely: pathlib.Path = tmp_path / 'lonely.py'
    lonely.write_text('value: int = 1\n')
    assert compat_typing.typing_findings(
        pair, ['spamlib', 'eggs'], lonely, tmp_path / 'work'
    ) == [
        Finding(
            'skip',
            'typing',
            'typed use',
            'lonely.py imports none of spamlib, eggs, so it checks nothing',
        )
    ]


def test_typed_use_that_is_not_python_is_a_skip(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_typing, 'run', never_run)
    broken: pathlib.Path = tmp_path / 'broken.py'
    broken.write_text('import spamlib\ndef (:\n')
    findings: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], broken, tmp_path / 'work'
    )
    assert [(f.severity, f.source, f.subject) for f in findings] == [
        ('skip', 'typing', 'typed use')
    ]
    assert findings[0].message.startswith('broken.py is not valid Python: ')


def test_typed_use_that_cannot_be_read_says_so(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_typing, 'run', never_run)
    folder: pathlib.Path = tmp_path / 'folder.py'
    folder.mkdir()
    findings: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], folder, tmp_path / 'work'
    )
    assert [(f.severity, f.source, f.subject) for f in findings] == [
        ('skip', 'typing', 'typed use')
    ]
    assert findings[0].message.startswith('folder.py could not be read: ')
    assert 'not valid Python' not in findings[0].message


def test_typed_use_in_another_encoding_is_read_the_way_python_reads_it(
    pair: Pair, tmp_path: pathlib.Path
) -> None:
    latin: pathlib.Path = tmp_path / 'latin.py'
    latin.write_bytes(
        b'# -*- coding: latin-1 -*-\nimport spamlib\nname = "caf\xe9"\n'
    )
    assert compat_typing.inspected(latin, ['spamlib']) == ('', [])


def test_typed_use_that_is_not_utf8_is_not_valid_python(
    pair: Pair, tmp_path: pathlib.Path
) -> None:
    broken: pathlib.Path = tmp_path / 'bytes.py'
    broken.write_bytes(b'import spamlib\nname = "caf\xe9"\n')
    reason, steering = compat_typing.inspected(broken, ['spamlib'])
    assert reason.startswith('bytes.py is not valid Python: ')
    assert steering == []


@pytest.mark.parametrize(
    ('source', 'line', 'comment'),
    [
        ('# type: ignore\nimport spamlib\n', 1, '# type: ignore'),
        (
            'import spamlib\n'
            'x: int = spamlib.cook(3)  # type: ignore[assignment]\n',
            2,
            '# type: ignore[assignment]',
        ),
        ('import spamlib  #type:ignore\n', 1, '#type:ignore'),
        # pyright reads the comment after another one as well.
        (
            'import spamlib  # noqa: F401 # type: ignore\n',
            1,
            '# noqa: F401 # type: ignore',
        ),
        (
            '# mypy: ignore-errors\nimport spamlib\n',
            1,
            '# mypy: ignore-errors',
        ),
        (
            'import spamlib\n# mypy: disable-error-code="override"\n',
            2,
            '# mypy: disable-error-code="override"',
        ),
        ('# pyright: basic\nimport spamlib\n', 1, '# pyright: basic'),
        ('# pyright: strict\nimport spamlib\n', 1, '# pyright: strict'),
        (
            '# pyright: reportIncompatibleMethodOverride=false\n',
            1,
            '# pyright: reportIncompatibleMethodOverride=false',
        ),
        (
            'import spamlib\n\nx: int = spamlib.cook(3)'
            '  # pyright: ignore[reportAssignmentType]\n',
            3,
            '# pyright: ignore[reportAssignmentType]',
        ),
        (
            'import spamlib  # basedpyright: ignore[reportUnusedImport]\n',
            1,
            '# basedpyright: ignore[reportUnusedImport]',
        ),
        (
            '# pyrefly: ignore-errors\nimport spamlib\n',
            1,
            '# pyrefly: ignore-errors',
        ),
        (
            'import spamlib  # pyrefly: ignore[bad-assignment]\n',
            1,
            '# pyrefly: ignore[bad-assignment]',
        ),
        (
            'import spamlib  # ty: ignore[invalid-assignment]\n',
            1,
            '# ty: ignore[invalid-assignment]',
        ),
    ],
)
def test_steering_comment_of_every_family_is_found(
    source: str, line: int, comment: str
) -> None:
    assert compat_typing.steering_comments(source.encode()) == [
        (line, comment)
    ]


@pytest.mark.parametrize(
    'source',
    [
        # The same text inside a string is no comment.
        'import spamlib\nx: str = "# type: ignore"\n',
        '"""How spamlib was used.\n\n# pyright: basic\n"""\nimport spamlib\n',
        "import spamlib\nx: str = 'spam  # mypy: ignore-errors'\n",
        # Comments that name no checker.
        'import spamlib  # the old way, see type: ignore in the docs\n',
        'x = []  # type: list[int]\n',
        '# typed against spamlib 1.0\nimport spamlib\n',
        'import spamlib  # noqa: F401\n',
        '# empty: nothing to see\nimport spamlib\n',
        '',
    ],
)
def test_text_that_steers_no_checker_is_left_alone(source: str) -> None:
    assert compat_typing.steering_comments(source.encode()) == []


def test_every_steering_comment_is_reported() -> None:
    source: str = (
        '# pyright: basic\n'
        'import spamlib\n'
        '\n'
        'x: int = spamlib.cook(3)  # type: ignore[assignment]\n'
    )
    assert compat_typing.steering_comments(source.encode()) == [
        (1, '# pyright: basic'),
        (4, '# type: ignore[assignment]'),
    ]


ALL_FIVE: list[str] = ['mypy', 'pyright', 'basedpyright', 'ty', 'pyrefly']


@pytest.mark.parametrize(
    ('comment', 'expected'),
    [
        ('# type: ignore', ALL_FIVE),
        ('#type:ignore', ALL_FIVE),
        ('# noqa: F401 # type: ignore', ALL_FIVE),
        # pyrefly reads this one as a comment for the whole file.
        ('# type: ignore-errors', ALL_FIVE),
        # Codes that do not name ty: ty leaves the comment alone.
        (
            '# type: ignore[assignment]',
            ['mypy', 'pyright', 'basedpyright', 'pyrefly'],
        ),
        (
            '# type: ignore[assignment, invalid-assignment]',
            ['mypy', 'pyright', 'basedpyright', 'pyrefly'],
        ),
        ('# type: ignore[ty:invalid-assignment]', ALL_FIVE),
        ('# type: ignore[assignment, ty:invalid-assignment]', ALL_FIVE),
        # Shapes that were not measured count as read.
        ('# type: ignore[]', ALL_FIVE),
        ('# type: ignore [assignment]', ALL_FIVE),
        ('# type: ignore[assignment', ALL_FIVE),
        # A second comment that ty does read, behind one that it does not.
        ('# type: ignore[assignment] # type: ignore', ALL_FIVE),
        ('# type: ignore[assignment] # ty: ignore', ALL_FIVE),
        ('# mypy: ignore-errors', ['mypy']),
        ('# mypy: disable-error-code="override"', ['mypy']),
        ('# pyright: basic', ['pyright', 'basedpyright']),
        (
            '# pyright: ignore[reportAssignmentType]',
            ['pyright', 'basedpyright'],
        ),
        ('# noqa: F401 # pyright: ignore', ['pyright', 'basedpyright']),
        ('# basedpyright: ignore[reportUnusedImport]', ['basedpyright']),
        ('# pyrefly: ignore-errors', ['pyrefly']),
        ('# pyrefly: ignore[bad-assignment]', ['pyrefly']),
        ('# ty: ignore[invalid-assignment]', ['ty']),
        ('# ty: see the docs', ['ty']),
        ('# mypy: ignore-errors # ty: ignore', ['mypy', 'ty']),
        ('# noqa: F401', []),
        ('# type: list[int]', []),
        ('# typed against spamlib 1.0', []),
        ('# the old way, see type: ignore in the docs', []),
        ('# type: ignored', []),
    ],
)
def test_readers_of_a_comment(comment: str, expected: list[str]) -> None:
    assert compat_typing.readers(comment) == frozenset(expected)


def test_every_reader_is_one_of_the_five() -> None:
    named: set[str] = set()
    for _, names in compat_typing.STEERING:
        named |= names
    assert named == {tool.name for tool in compat_typing.CHECKERS}


def ran(tool: Checker, *args: object) -> list[Finding]:
    """Stand in for a checker run."""
    return [Finding('info', LABEL, tool.name, 'ran')]


def test_steering_comment_skips_only_the_checkers_that_read_it(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_typing, 'checker_findings', ran)
    steered: pathlib.Path = tmp_path / 'steered.py'
    steered.write_text('# pyright: basic\nimport spamlib\n')
    reason: str = (
        'steered.py tells {} what to ignore or how to check, which hides a '
        'break on both trees: line 1 "# pyright: basic"'
    )
    assert compat_typing.typing_findings(
        pair, ['spamlib'], steered, tmp_path / 'work'
    ) == [
        Finding('info', LABEL, 'mypy', 'ran'),
        Finding('skip', LABEL, 'pyright', reason.format('pyright')),
        Finding('skip', LABEL, 'basedpyright', reason.format('basedpyright')),
        Finding('info', LABEL, 'ty', 'ran'),
        Finding('info', LABEL, 'pyrefly', 'ran'),
    ]


def test_skipped_checker_is_told_only_the_comments_it_reads(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every checker reads one of the comments here, so none of them starts.
    monkeypatch.setattr(compat_typing, 'run', never_run)
    steered: pathlib.Path = tmp_path / 'steered.py'
    steered.write_text(
        '# pyright: basic\n'
        'import spamlib\n'
        '\n'
        'x: int = spamlib.cook(3)  # type: ignore[assignment]\n'
        'y: int = spamlib.cook(4)  # ty: ignore[invalid-assignment]\n'
    )
    found: list[Finding] = compat_typing.typing_findings(
        pair, ['spamlib'], steered, tmp_path / 'work'
    )
    assert [(f.severity, f.source, f.subject) for f in found] == [
        ('skip', LABEL, name) for name in ALL_FIVE
    ]
    start: str = (
        'steered.py tells {} what to ignore or how to check, which hides a '
        'break on both trees: '
    )
    ignore: str = 'line 4 "# type: ignore[assignment]"'
    basic: str = 'line 1 "# pyright: basic"'
    assert [f.message for f in found] == [
        start.format('mypy') + ignore,
        start.format('pyright') + f'{basic}, {ignore}',
        start.format('basedpyright') + f'{basic}, {ignore}',
        start.format('ty') + 'line 5 "# ty: ignore[invalid-assignment]"',
        start.format('pyrefly') + ignore,
    ]


def test_steering_skip_of_two_pythons_is_one_line(
    pair: Pair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def quiet(*args: object) -> list[Finding]:
        return []

    monkeypatch.setattr(compat_typing, 'checker_findings', quiet)
    steered: pathlib.Path = tmp_path / 'steered.py'
    steered.write_text('# mypy: ignore-errors\nimport spamlib\n')
    older: Pair = Pair(pair.python, '3.10', pair.old, pair.new)
    found: list[Finding] = [
        finding
        for each in (older, pair)
        for finding in compat_typing.typing_findings(
            each, ['spamlib'], steered, tmp_path / 'work'
        )
    ]
    assert check_compat.merge_versions(found) == [
        Finding(
            'skip',
            'typing 3.10,3.13',
            'mypy',
            'steered.py tells mypy what to ignore or how to check, which '
            'hides a break on both trees: line 1 "# mypy: ignore-errors"',
        )
    ]


def test_typed_use_with_a_steering_comment_is_still_usable(
    tmp_path: pathlib.Path,
) -> None:
    steered: pathlib.Path = tmp_path / 'steered.py'
    steered.write_text('# pyright: basic\nimport spamlib\n')
    assert compat_typing.inspected(steered, ['spamlib']) == (
        '',
        [(1, '# pyright: basic')],
    )


def test_typed_use_with_the_text_in_a_string_is_checked(
    pair: Pair, tmp_path: pathlib.Path
) -> None:
    quoted: pathlib.Path = tmp_path / 'quoted.py'
    quoted.write_text('import spamlib\nx: str = "# type: ignore"\n')
    assert compat_typing.inspected(quoted, ['spamlib']) == ('', [])
