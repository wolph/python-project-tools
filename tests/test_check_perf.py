"""Tests for ``ppt check-perf``: the verdict, the rounds and the command."""

from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import re
import signal
import subprocess
import sys
import textwrap
import typing

import pytest

from python_project_tools import check_perf, perf_runner, release_trees
from python_project_tools.check_perf import Round
from python_project_tools.compat_rules import Finding

LABEL: str = 'perf 3.13'
KEY: str = 'spamutils.to_int'
SPAM: str = '/opt/spam/cpython-3.10.22-macos-aarch64-none/bin/python3.10'
NATIVE: release_trees.Build = release_trees.Build(
    'cpython', '3.10.22', 'darwin', 'arm64', False, pathlib.Path(SPAM)
)
TRANSLATED: release_trees.Build = dataclasses.replace(
    NATIVE,
    machine='x86_64',
    path=pathlib.Path(SPAM.replace('aarch64', 'x86_64')),
)
FREE: release_trees.Build = release_trees.Build(
    'cpython',
    '3.14.9',
    'darwin',
    'arm64',
    True,
    pathlib.Path(
        '/opt/spam/cpython-3.14.9+freethreaded-macos-aarch64-none/bin/'
        'python3.14t'
    ),
)


def rounds(*pairs: tuple[check_perf.Value, check_perf.Value]) -> list[Round]:
    return [Round(old, new) for old, new in pairs]


def one(
    samples: check_perf.Samples,
    threshold: float = 5,
    names: check_perf.Names | None = None,
) -> Finding:
    """The single finding a one-metric sample gives."""
    findings: list[Finding] = check_perf.verdict(
        samples, LABEL, threshold, names
    )
    assert len(findings) == 1
    return findings[0]


def test_slower_in_every_round_is_a_slowdown() -> None:
    samples: check_perf.Samples = {
        KEY: {'time': rounds((0.278, 0.3003), (0.280, 0.301), (0.279, 0.3016))}
    }
    assert one(samples) == Finding(
        'slow',
        LABEL,
        KEY,
        'time: 278.0 ms -> 300.3 ms (+8.0%, +7.5%, +8.1%)',
    )


OVER: str = ', over the threshold in {} of {} rounds'


@pytest.mark.parametrize(
    ('percents', 'severity', 'ending'),
    [
        ((20, 20, 20), 'slow', ''),
        # The numpy-stl loss of 7 percent read +3.8%, +7.8%, +8.9%: one
        # round under the threshold must not hide the other two.
        ((2, 20, 20), 'slow', ''),
        ((20, 2, 20), 'slow', ''),
        ((20, 2, 2), 'info', OVER.format(1, 3)),
        ((2, 2, 20), 'info', OVER.format(1, 3)),
        ((2, 2, 2), 'info', ''),
        # A tie is not more than half.
        ((20, 2), 'info', OVER.format(1, 2)),
        ((20, 20), 'slow', ''),
        ((20,), 'slow', ''),
        ((2,), 'info', ''),
        ((20, 20, 2, 2), 'info', OVER.format(2, 4)),
        ((20, 20, 20, 2), 'slow', ''),
        ((20, 20, 20, 2, 2), 'slow', ''),
        ((20, 20, 2, 2, 2), 'info', OVER.format(2, 5)),
    ],
)
def test_slowdown_is_a_loss_in_more_than_half_of_the_rounds(
    percents: tuple[int, ...], severity: str, ending: str
) -> None:
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds(
                *[(1e-6, 1e-6 * (100 + percent) / 100) for percent in percents]
            )
        }
    }
    shown: str = ', '.join(f'+{percent}.0%' for percent in percents)
    # The figures are the best of each side, whatever the rounds decide.
    best: str = f'{1 + min(percents) / 100:.1f} us'
    assert one(samples) == Finding(
        severity, LABEL, KEY, f'time: 1.0 us -> {best} ({shown}){ending}'
    )


def test_ratio_on_the_threshold_is_not_a_slowdown() -> None:
    samples: check_perf.Samples = {KEY: {'time': rounds((1.0, 2.0))}}
    assert one(samples, threshold=100).severity == 'info'
    assert one(samples, threshold=99).severity == 'slow'


def test_faster_result_is_reported_with_its_figures() -> None:
    samples: check_perf.Samples = {
        KEY: {'time': rounds((2e-3, 1e-3), (2e-3, 1e-3), (2e-3, 1e-3))}
    }
    assert one(samples) == Finding(
        'info', LABEL, KEY, 'time: 2.0 ms -> 1.0 ms (-50.0%, -50.0%, -50.0%)'
    )


def test_memory_increase_under_the_floor_is_not_a_slowdown() -> None:
    samples: check_perf.Samples = {
        KEY: {'memory': rounds((4000, 5023), (4000, 5023), (4000, 5023))}
    }
    finding: Finding = one(samples)
    assert finding.severity == 'info'
    assert finding.message == (
        'memory: 3.9 KiB -> 4.9 KiB (+25.6%, +25.6%, +25.6%), '
        'under the floor of 1024 bytes'
    )


def test_memory_increase_of_the_floor_or_more_is_a_slowdown() -> None:
    samples: check_perf.Samples = {
        KEY: {'memory': rounds((4000, 5024), (4000, 5024), (4000, 5024))}
    }
    assert one(samples) == Finding(
        'slow',
        LABEL,
        KEY,
        'memory: 3.9 KiB -> 4.9 KiB (+25.6%, +25.6%, +25.6%)',
    )


FLOORED: str = ', under the floor of 1024 bytes'


@pytest.mark.parametrize(
    ('news', 'severity', 'ending'),
    [
        # Every round is 25 percent over. 5024 reaches the floor, 5023 does
        # not.
        ((5024, 5024, 5024), 'slow', ''),
        ((5024, 5024, 5023), 'slow', ''),
        ((5024, 5023, 5023), 'info', FLOORED),
        ((5023, 5023, 5023), 'info', FLOORED),
        ((5024, 5023), 'info', FLOORED),
        ((5024, 5024), 'slow', ''),
        ((5024,), 'slow', ''),
        ((5023,), 'info', FLOORED),
        # Over the threshold in a minority only: the floor is not what
        # held it back.
        ((9000, 4000, 4000), 'info', OVER.format(1, 3)),
    ],
)
def test_memory_floor_follows_the_majority_of_the_rounds(
    news: tuple[int, ...], severity: str, ending: str
) -> None:
    samples: check_perf.Samples = {
        KEY: {'memory': rounds(*[(4000, new) for new in news])}
    }
    finding: Finding = one(samples)
    assert finding.severity == severity
    assert finding.message.endswith(f'%){ending}')


def test_round_counts_only_when_it_is_over_and_reaches_the_floor() -> None:
    # Two rounds are over the threshold and two reach the floor, and only
    # the first round does both. One round with a real loss is no majority.
    samples: check_perf.Samples = {
        KEY: {'memory': rounds((4000, 9000), (4000, 4500), (100_000, 101_100))}
    }
    finding: Finding = one(samples)
    assert finding.severity == 'info'
    assert finding.message.endswith(f'(+125.0%, +12.5%, +1.1%){FLOORED}')


def test_time_has_no_floor() -> None:
    samples: check_perf.Samples = {KEY: {'time': rounds((1e-9, 2e-9))}}
    assert one(samples).severity == 'slow'


def test_old_peak_of_zero_bytes_does_not_divide_by_zero() -> None:
    small: check_perf.Samples = {KEY: {'memory': rounds((0, 512), (0, 512))}}
    assert one(small).severity == 'info'
    assert one(small).message.startswith('memory: 0 B -> 512 B (+inf%, +inf%)')
    large: check_perf.Samples = {KEY: {'memory': rounds((0, 4096), (0, 4096))}}
    assert one(large) == Finding(
        'slow', LABEL, KEY, 'memory: 0 B -> 4.0 KiB (+inf%, +inf%)'
    )
    none: check_perf.Samples = {KEY: {'memory': rounds((0, 0), (0, 0))}}
    assert one(none) == Finding(
        'info', LABEL, KEY, 'memory: 0 B -> 0 B (+0.0%, +0.0%)'
    )


def test_metric_without_rounds_is_never_a_slowdown() -> None:
    assert check_perf.verdict({KEY: {'time': []}}, LABEL, 5) == []


def test_every_metric_of_a_case_gets_its_own_finding() -> None:
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds((1e-6, 2e-6), (1e-6, 2e-6)),
            'memory': rounds((4096, 4096), (4096, 4096)),
        }
    }
    findings: list[Finding] = check_perf.verdict(samples, LABEL, 5)
    assert [(f.severity, f.message.split(':')[0]) for f in findings] == [
        ('slow', 'time'),
        ('info', 'memory'),
    ]


def test_import_time_is_one_metric_with_the_package_as_subject() -> None:
    samples: check_perf.Samples = {
        'import spamutils': {
            'import': rounds((0.010, 0.012), (0.010, 0.012), (0.010, 0.012))
        }
    }
    assert one(samples) == Finding(
        'slow',
        LABEL,
        'import spamutils',
        'time: 10.0 ms -> 12.0 ms (+20.0%, +20.0%, +20.0%)',
    )


def test_case_that_raises_on_the_new_code_only_is_a_break() -> None:
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds(
                (1e-6, 'TypeError: boom'), (1e-6, 'TypeError: boom')
            ),
            'memory': rounds(
                (300, 'TypeError: boom'), (300, 'TypeError: boom')
            ),
        }
    }
    assert one(samples) == Finding(
        'break',
        LABEL,
        KEY,
        'runs on the old release (time: 1.0 us, memory: 300 B), '
        'raises on the new code: TypeError: boom '
        '(time in all 2 rounds, memory in all 2 rounds)',
    )


NEW_ONLY: check_perf.Names = {KEY: check_perf.Existence(old=False, new=True)}
BOTH: check_perf.Names = {KEY: check_perf.Existence(old=True, new=True)}
SIX: str = "ModuleNotFoundError: No module named 'six'"


def old_only(error: str) -> check_perf.Samples:
    """A case that raises on the old release and runs on the new code."""
    return {
        KEY: {
            'time': rounds((error, 2e-6), (error, 1.5e-6)),
            'memory': rounds((error, 2048), (error, 2048)),
        }
    }


@pytest.mark.parametrize(
    'error',
    [
        "AttributeError: module 'spamutils' has no attribute 'to_int'",
        "ImportError: cannot import name 'to_int' from 'spamutils'",
        "ModuleNotFoundError: No module named 'spamutils.eggs'",
        "NameError: name 'to_int' is not defined",
        # The class of the error proves nothing either way: the name does.
        "TypeError: 'NoneType' object is not callable",
    ],
)
def test_case_whose_name_the_old_release_lacks_is_an_addition(
    error: str,
) -> None:
    assert one(old_only(error), names=NEW_ONLY) == Finding(
        'add',
        LABEL,
        KEY,
        'not in the old release, new code: time: 1.5 us, memory: 2.0 KiB, '
        f'old release: {error} (time in all 2 rounds, memory in all 2 rounds)',
    )


@pytest.mark.parametrize(
    'error',
    [
        SIX,
        "AttributeError: module 'six' has no attribute 'moves'",
        "ImportError: cannot import name 'quote' from 'urllib'",
        "NameError: name 'unicode' is not defined",
    ],
)
def test_case_that_cannot_run_on_the_old_release_is_not_an_addition(
    error: str,
) -> None:
    # The name is there, so the old release has the function and could not
    # run it: a dependency the new wheel dropped, or an old bug.
    assert one(old_only(error), names=BOTH) == Finding(
        'skip',
        LABEL,
        KEY,
        f'could not run on the old release: {error} '
        '(time in all 2 rounds, memory in all 2 rounds)',
    )


def test_case_that_raises_on_the_old_release_without_proof_is_skipped() -> (
    None
):
    error: str = "AttributeError: module 'spamutils' has no attribute 'to_int'"
    samples: check_perf.Samples = {
        KEY: {'time': rounds((error, 2e-6), (error, 2e-6))}
    }
    assert one(samples) == Finding(
        'skip',
        LABEL,
        KEY,
        f'could not run on the old release: {error} (time in all 2 rounds)',
    )
    assert one(samples, names={}) == one(samples)


@pytest.mark.parametrize(
    ('existence', 'ending'),
    [
        (
            check_perf.Existence(old=SIX, new=True),
            f', and whether {KEY} exists there could not be told: {SIX}',
        ),
        (
            check_perf.Existence(old=False, new=False),
            f', and {KEY} is not in the new code either',
        ),
        (
            check_perf.Existence(old=False, new='RuntimeError: no spam'),
            f', and whether {KEY} exists in the new code could not be '
            'told: RuntimeError: no spam',
        ),
    ],
)
def test_name_that_is_not_proven_new_is_skipped_with_the_reason(
    existence: check_perf.Existence, ending: str
) -> None:
    samples: check_perf.Samples = {
        f'{KEY} [default]': {'time': rounds((SIX, 2e-6))}
    }
    finding: Finding = one(samples, names={f'{KEY} [default]': existence})
    assert finding.severity == 'skip'
    assert finding.message == (
        f'could not run on the old release: {SIX} (time in round 1 of 1)'
        f'{ending}'
    )


def test_import_that_raises_on_the_old_release_only_is_skipped() -> None:
    # An old release that no longer imports was not compared with anything.
    samples: check_perf.Samples = {
        'import spamutils': {'import': rounds((SIX, 0.01), (SIX, 0.01))}
    }
    assert one(samples, names=BOTH) == Finding(
        'skip',
        LABEL,
        'import spamutils',
        f'could not run on the old release: {SIX} (time in all 2 rounds)',
    )


def test_case_that_raises_on_both_sides_is_skipped() -> None:
    same: check_perf.Samples = {
        KEY: {'time': rounds(('ValueError: spam', 'ValueError: spam'))}
    }
    assert one(same) == Finding(
        'skip',
        LABEL,
        KEY,
        'raises on both sides: ValueError: spam (time in round 1 of 1)',
    )
    differs: check_perf.Samples = {
        KEY: {'time': rounds(('ValueError: spam', 'TypeError: eggs'))}
    }
    assert one(differs) == Finding(
        'skip',
        LABEL,
        KEY,
        'raises on both sides, old: ValueError: spam (time in round 1 of 1), '
        'new: TypeError: eggs (time in round 1 of 1)',
    )


def test_same_error_in_other_rounds_is_reported_per_side() -> None:
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds(
                ('ValueError: spam', 'ValueError: spam'),
                (1e-6, 'ValueError: spam'),
            )
        }
    }
    # Names that prove an addition change nothing when both sides raise.
    assert one(samples, names=NEW_ONLY) == Finding(
        'skip',
        LABEL,
        KEY,
        'raises on both sides, old: ValueError: spam (time in round 1 of 2), '
        'new: ValueError: spam (time in all 2 rounds)',
    )


def test_case_that_raises_in_one_round_only_still_counts_as_raising() -> None:
    samples: check_perf.Samples = {
        KEY: {'time': rounds((1e-6, 1e-6), (1e-6, 'OSError: flaky spam'))}
    }
    assert one(samples) == Finding(
        'break',
        LABEL,
        KEY,
        'runs on the old release (time: 1.0 us), raises on the new code: '
        'OSError: flaky spam (time in round 2 of 2)',
    )


def test_raising_case_says_which_metric_and_round_raised() -> None:
    # The time figures of this case are thrown away with it, so the message
    # has to say that one metric in two rounds is all that went wrong.
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds((1e-6, 2e-6), (1e-6, 2e-6), (1e-6, 2e-6)),
            'memory': rounds(
                (300, 'MemoryError: spam'),
                (300, 'OSError: eggs'),
                (300, 'MemoryError: spam'),
            ),
        }
    }
    assert one(samples).message == (
        'runs on the old release (time: 1.0 us, memory: 300 B), '
        'raises on the new code: '
        'MemoryError: spam (memory in rounds 1, 3 of 3) | '
        'OSError: eggs (memory in round 2 of 3)'
    )


def test_sorted_findings_put_the_worst_first() -> None:
    severities: list[str] = [
        'info',
        'add',
        'accepted',
        'skip',
        'missing',
        'slow',
        'break',
    ]
    findings: list[Finding] = [
        Finding(severity, LABEL, KEY, 'spam') for severity in severities
    ]
    assert [f.severity for f in check_perf.sort_findings(findings)] == [
        'break',
        'slow',
        'missing',
        'skip',
        'accepted',
        'add',
        'info',
    ]


# An accepted slowdown.

LOSS: str = 'trades 7 percent time for 73 percent less peak memory, #257'
TAKEN: check_perf.Accepted = {KEY: check_perf.Acceptance('4.1.4', LOSS)}
SLOWER: check_perf.Samples = {
    KEY: {
        'time': rounds((1.0, 1.07), (1.0, 1.08)),
        'memory': rounds((4096, 4096), (4096, 4096)),
    }
}
TIME_LOSS: str = 'time: 1.0 s -> 1.1 s (+7.0%, +8.0%)'
SAME_PEAK: str = 'memory: 4.0 KiB -> 4.0 KiB (+0.0%, +0.0%)'


def judged(
    samples: check_perf.Samples,
    against: str,
    accepted: check_perf.Accepted | None = None,
    names: check_perf.Names | None = None,
) -> list[Finding]:
    """The verdict on samples of a run against a release."""
    return check_perf.verdict(
        samples,
        LABEL,
        5,
        names,
        TAKEN if accepted is None else accepted,
        against,
    )


def test_accepted_slowdown_is_accepted_against_its_release() -> None:
    assert judged(SLOWER, '4.1.4') == [
        Finding(
            'accepted',
            LABEL,
            KEY,
            f'{TIME_LOSS}, accepted against 4.1.4: {LOSS}',
        ),
        Finding('info', LABEL, KEY, SAME_PEAK),
    ]


IMPORT: str = 'import spamutils'
SLOW_IMPORT: check_perf.Samples = {
    IMPORT: {'import': rounds((1e-3, 1.07e-3), (1e-3, 1.08e-3))}
}
IMPORT_LOSS: str = 'time: 1.0 ms -> 1.1 ms (+7.0%, +8.0%)'
MORE: str = 'two more converters, #9'


def test_slower_import_is_accepted_under_its_subject() -> None:
    # The import has no case in the workload, so its entry is filed under
    # the subject that the report prints for it.
    taken: check_perf.Accepted = {IMPORT: check_perf.Acceptance('4.1.4', MORE)}
    assert judged(SLOW_IMPORT, '4.1.4', taken) == [
        Finding(
            'accepted',
            LABEL,
            IMPORT,
            f'{IMPORT_LOSS}, accepted against 4.1.4: {MORE}',
        )
    ]


def test_slower_import_is_not_accepted_by_the_entry_of_a_case() -> None:
    assert judged(SLOW_IMPORT, '4.1.4') == [
        Finding('slow', LABEL, IMPORT, IMPORT_LOSS)
    ]


def test_acceptance_covers_every_slow_metric_of_the_case() -> None:
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds((1.0, 1.07), (1.0, 1.08)),
            'memory': rounds((4096, 8192), (4096, 8192)),
        }
    }
    findings: list[Finding] = judged(samples, '4.1.4')
    assert [finding.severity for finding in findings] == ['accepted'] * 2
    assert findings[1].message == (
        'memory: 4.0 KiB -> 8.0 KiB (+100.0%, +100.0%), '
        f'accepted against 4.1.4: {LOSS}'
    )


@pytest.mark.parametrize(
    ('written', 'against', 'severity'),
    [
        ('4.1.4', '4.1.4', 'accepted'),
        # One leading v is how a tag spells the same release.
        ('v4.1.4', '4.1.4', 'accepted'),
        ('4.1.4', 'v4.1.4', 'accepted'),
        ('v4.1.4', 'v4.1.4', 'accepted'),
        ('vv4.1.4', '4.1.4', 'slow'),
        ('4.1.4', '4.1.40', 'slow'),
        ('4.1.4', '4.1', 'slow'),
        ('4.1.4', '4.2.0', 'slow'),
        ('4.1.4', '', 'slow'),
    ],
)
def test_acceptance_holds_for_the_release_it_names_only(
    written: str, against: str, severity: str
) -> None:
    accepted: check_perf.Accepted = {KEY: check_perf.Acceptance(written, LOSS)}
    assert judged(SLOWER, against, accepted)[0].severity == severity


def test_acceptance_against_another_release_says_why_it_came_back() -> None:
    assert judged(SLOWER, '4.2.0') == [
        Finding(
            'slow',
            LABEL,
            KEY,
            f'{TIME_LOSS}, the acceptance against 4.1.4 does not apply '
            'to 4.2.0',
        ),
        Finding('info', LABEL, KEY, SAME_PEAK),
    ]


def test_release_is_printed_the_way_it_was_written() -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('v4.1.4', LOSS)
    }
    assert judged(SLOWER, '4.1.4', accepted)[0].message.endswith(
        f', accepted against v4.1.4: {LOSS}'
    )
    assert judged(SLOWER, 'v4.2.0', accepted)[0].message.endswith(
        ', the acceptance against v4.1.4 does not apply to v4.2.0'
    )


STEADY: check_perf.Samples = {
    KEY: {
        'time': rounds((1.0, 1.0), (1.0, 1.0)),
        'memory': rounds((4096, 4096), (4096, 4096)),
    }
}


def test_accepted_case_that_is_not_slow_says_so_once() -> None:
    assert judged(STEADY, '4.1.4') == [
        Finding('info', LABEL, KEY, 'time: 1.0 s -> 1.0 s (+0.0%, +0.0%)'),
        Finding('info', LABEL, KEY, SAME_PEAK),
        Finding(
            'info',
            LABEL,
            KEY,
            'no metric was slow in this run, so the acceptance against '
            '4.1.4 is no longer needed on this Python',
        ),
    ]


def test_acceptance_against_another_release_does_nothing_without_a_loss() -> (
    None
):
    assert judged(STEADY, '4.2.0') == check_perf.verdict(STEADY, LABEL, 5)


@pytest.mark.parametrize(
    ('old', 'new', 'names', 'severity'),
    [
        (1.0, 'TypeError: boom', BOTH, 'break'),
        ('TypeError: boom', 'TypeError: boom', BOTH, 'skip'),
        ('TypeError: boom', 1.0, BOTH, 'skip'),
        ('AttributeError: no to_int', 1.0, NEW_ONLY, 'add'),
    ],
)
def test_case_that_raised_is_never_accepted(
    old: check_perf.Value,
    new: check_perf.Value,
    names: check_perf.Names,
    severity: str,
) -> None:
    # Nothing was compared, so there is no loss to accept, and nothing
    # that says the acceptance is no longer needed either.
    samples: check_perf.Samples = {KEY: {'time': rounds((old, new))}}
    plain: list[Finding] = check_perf.verdict(samples, LABEL, 5, names)
    assert [finding.severity for finding in plain] == [severity]
    assert judged(samples, '4.1.4', names=names) == plain


def test_acceptance_of_one_case_leaves_the_others_alone() -> None:
    other: str = 'spamutils.parse_port'
    samples: check_perf.Samples = {
        KEY: {'time': rounds((1.0, 1.07))},
        other: {'time': rounds((1.0, 1.07))},
        'import spamutils': {'import': rounds((1.0, 1.07))},
    }
    findings: list[Finding] = judged(samples, '4.1.4')
    assert [(finding.subject, finding.severity) for finding in findings] == [
        (KEY, 'accepted'),
        (other, 'slow'),
        ('import spamutils', 'slow'),
    ]
    assert findings[1].message == 'time: 1.0 s -> 1.1 s (+7.0%)'


def test_verdict_without_accepted_entries_is_as_before() -> None:
    assert judged(SLOWER, '4.1.4', accepted={}) == check_perf.verdict(
        SLOWER, LABEL, 5
    )
    assert check_perf.verdict(SLOWER, LABEL, 5)[0] == Finding(
        'slow', LABEL, KEY, TIME_LOSS
    )


# A slowdown counts only when a second measurement confirms it.

LOSING: check_perf.Samples = {
    KEY: {'time': rounds((0.2630, 0.2785), (0.2599, 0.2797), (0.2600, 0.2798))}
}
LOSING_LINE: str = 'time: 259.9 ms -> 278.5 ms (+5.9%, +7.6%, +7.6%)'
UNCONFIRMED: str = ', not confirmed by a second measurement ({})'
SECOND: str = ' of the second measurement'


def again(
    *pairs: tuple[check_perf.Value, check_perf.Value], metric: str = 'time'
) -> check_perf.Samples:
    """A second measurement of one metric of the case."""
    return {KEY: {metric: rounds(*pairs)}}


def twice(
    first: check_perf.Samples,
    second: check_perf.Samples,
    against: str = '',
    accepted: check_perf.Accepted | None = None,
    names: check_perf.Names | None = None,
) -> list[Finding]:
    """The verdict on a first and a second measurement."""
    return check_perf.verdict(
        first, LABEL, 5, names, accepted, against, second
    )


def test_slowdown_that_the_second_measurement_confirms_counts() -> None:
    second: check_perf.Samples = again((1.0, 1.061), (1.0, 1.10), (1.0, 1.046))
    assert twice(LOSING, second) == [
        Finding(
            'slow',
            LABEL,
            KEY,
            f'{LOSING_LINE}, confirmed (+6.1%, +10.0%, +4.6%)',
        )
    ]


def test_slowdown_that_the_second_measurement_does_not_confirm_is_info() -> (
    None
):
    # What a busy machine made of an import that did not change.
    first: check_perf.Samples = {
        'import spamutils': {
            'import': rounds(
                (0.003, 0.003198), (0.003, 0.003153), (0.003, 0.002964)
            )
        }
    }
    second: check_perf.Samples = {
        'import spamutils': {
            'import': rounds((1.0, 1.004), (1.0, 0.99), (1.0, 1.052))
        }
    }
    assert twice(first, second) == [
        Finding(
            'info',
            LABEL,
            'import spamutils',
            'time: 3.0 ms -> 3.0 ms (+6.6%, +5.1%, -1.2%)'
            + UNCONFIRMED.format('+0.4%, -1.0%, +5.2%'),
        )
    ]


@pytest.mark.parametrize(
    ('news', 'severity'),
    [
        ((1.07, 1.07, 1.07), 'slow'),
        ((1.07, 1.0, 1.07), 'slow'),
        ((1.0, 1.07, 1.0), 'info'),
        ((1.0, 1.0, 1.0), 'info'),
        ((1.07, 1.07), 'slow'),
        # A tie is not more than half, in the second measurement either.
        ((1.07, 1.0), 'info'),
        ((1.07,), 'slow'),
        ((1.0,), 'info'),
        # On the threshold is not over it.
        ((1.05, 1.05, 1.05), 'info'),
    ],
)
def test_second_measurement_needs_more_than_half_of_its_rounds_as_well(
    news: tuple[float, ...], severity: str
) -> None:
    second: check_perf.Samples = again(*[(1.0, new) for new in news])
    finding: Finding = twice(LOSING, second)[0]
    assert finding.severity == severity
    assert finding.message.startswith(
        f'{LOSING_LINE}, confirmed ('
        if severity == 'slow'
        else f'{LOSING_LINE}, not confirmed by a second measurement ('
    )


def test_second_measurement_of_memory_keeps_the_floor() -> None:
    first: check_perf.Samples = {
        KEY: {'memory': rounds((4096, 8192), (4096, 8192))}
    }
    # Over the threshold twice, and less than 1024 bytes more both times.
    under: check_perf.Samples = again(
        (4096, 4596), (4096, 4596), metric='memory'
    )
    assert twice(first, under) == [
        Finding(
            'info',
            LABEL,
            KEY,
            'memory: 4.0 KiB -> 8.0 KiB (+100.0%, +100.0%)'
            + UNCONFIRMED.format('+12.2%, +12.2%'),
        )
    ]
    over: check_perf.Samples = again(
        (4096, 8192), (4096, 5120), metric='memory'
    )
    assert twice(first, over)[0] == Finding(
        'slow',
        LABEL,
        KEY,
        'memory: 4.0 KiB -> 8.0 KiB (+100.0%, +100.0%), '
        'confirmed (+100.0%, +25.0%)',
    )


def test_every_slow_metric_is_confirmed_on_its_own() -> None:
    first: check_perf.Samples = {
        KEY: {
            'time': rounds((1.0, 1.07), (1.0, 1.08)),
            'memory': rounds((4096, 8192), (4096, 8192)),
        }
    }
    second: check_perf.Samples = {
        KEY: {
            'time': rounds((1.0, 1.01), (1.0, 0.99)),
            'memory': rounds((4096, 8192), (4096, 8192)),
        }
    }
    assert twice(first, second) == [
        Finding(
            'info',
            LABEL,
            KEY,
            TIME_LOSS + UNCONFIRMED.format('+1.0%, -1.0%'),
        ),
        Finding(
            'slow',
            LABEL,
            KEY,
            'memory: 4.0 KiB -> 8.0 KiB (+100.0%, +100.0%), '
            'confirmed (+100.0%, +100.0%)',
        ),
    ]


def test_metric_that_was_not_slow_ignores_a_second_measurement() -> None:
    # Only a slowdown is measured again. Figures for anything else change
    # nothing, so a second measurement can never make a case slow.
    second: check_perf.Samples = {
        KEY: {
            'time': rounds((1.0, 2.0), (1.0, 2.0)),
            'memory': rounds((4096, 8192), (4096, 8192)),
        }
    }
    assert twice(STEADY, second) == check_perf.verdict(STEADY, LABEL, 5)


@pytest.mark.parametrize(
    'second',
    [
        {},
        {KEY: {}},
        {KEY: {'time': []}},
        {KEY: {'memory': rounds((4096, 4096))}},
        {'spamutils.parse_port': {'time': rounds((1.0, 1.07))}},
    ],
)
def test_slowdown_that_was_not_measured_again_is_refused(
    second: check_perf.Samples,
) -> None:
    # Reported as slow it would fail the check on one measurement, and
    # reported as not confirmed it would pass on a measurement nobody took.
    with pytest.raises(
        release_trees.SetupError,
        match=f'the time of {KEY} was slow and was not measured a second',
    ):
        twice(LOSING, second)


def test_verdict_without_a_second_measurement_judges_the_first_alone() -> None:
    assert check_perf.verdict(LOSING, LABEL, 5) == [
        Finding('slow', LABEL, KEY, LOSING_LINE)
    ]


@pytest.mark.parametrize(
    ('second', 'severity', 'message'),
    [
        (
            again((1.0, 1.07), (1.0, 'OSError: no spam'), (1.0, 1.07)),
            'break',
            'runs on the old release (time: 259.9 ms, memory: 4.0 KiB), '
            'raises on the new code: OSError: no spam (time in round 2 of '
            f'3{SECOND})',
        ),
        (
            again(
                ('OSError: no spam', 'OSError: no spam'),
                ('OSError: no spam', 'OSError: no spam'),
            ),
            'skip',
            'raises on both sides: OSError: no spam (time in all 2 '
            f'rounds{SECOND})',
        ),
        (
            again(('OSError: no spam', 1.07), (1.0, 1.07)),
            'skip',
            'could not run on the old release: OSError: no spam (time in '
            f'round 1 of 2{SECOND})',
        ),
    ],
)
def test_case_that_raises_in_the_second_measurement_follows_the_error_rules(
    second: check_perf.Samples, severity: str, message: str
) -> None:
    first: check_perf.Samples = {
        KEY: {**LOSING[KEY], 'memory': rounds((4096, 4096))}
    }
    # One finding: an error discards every figure of the case, the figures
    # of the first measurement and of the other metric as well.
    assert twice(first, second, names=BOTH) == [
        Finding(severity, LABEL, KEY, message)
    ]


def test_accepted_slowdown_that_is_confirmed_is_accepted() -> None:
    second: check_perf.Samples = again((1.0, 1.07), (1.0, 1.08))
    findings: list[Finding] = twice(SLOWER, second, '4.1.4', TAKEN)
    assert findings == [
        Finding(
            'accepted',
            LABEL,
            KEY,
            f'{TIME_LOSS}, confirmed (+7.0%, +8.0%), accepted against '
            f'4.1.4: {LOSS}',
        ),
        Finding('info', LABEL, KEY, SAME_PEAK),
    ]
    assert twice(SLOWER, second, '4.2.0', TAKEN)[0] == Finding(
        'slow',
        LABEL,
        KEY,
        f'{TIME_LOSS}, confirmed (+7.0%, +8.0%), the acceptance against '
        '4.1.4 does not apply to 4.2.0',
    )


def test_accepted_slowdown_that_is_not_confirmed_keeps_its_acceptance() -> (
    None
):
    # The first measurement saw the loss and the second did not. That is
    # no proof that the loss is gone, so nobody is told to drop the entry.
    second: check_perf.Samples = again((1.0, 1.0), (1.0, 1.01))
    assert twice(SLOWER, second, '4.1.4', TAKEN) == [
        Finding(
            'info',
            LABEL,
            KEY,
            TIME_LOSS + UNCONFIRMED.format('+0.0%, +1.0%'),
        ),
        Finding('info', LABEL, KEY, SAME_PEAK),
    ]


def test_suspects_are_the_slow_metrics_of_the_cases_that_ran() -> None:
    both: str = 'spamutils.fry'
    samples: check_perf.Samples = {
        KEY: {
            'time': rounds((1.0, 1.07), (1.0, 1.0), (1.0, 1.08)),
            'memory': rounds((4096, 4096)) * 3,
        },
        'spamutils.parse_port': {'time': rounds((1.0, 1.07), (1.0, 1.0))},
        both: {
            'time': rounds((1.0, 2.0)),
            'memory': rounds((4096, 8192)),
        },
        # A case that raised was compared with nothing.
        'spamutils.boom': {
            'time': rounds((1.0, 2.0), (1.0, 2.0)),
            'memory': rounds((4096, 'MemoryError: spam'), (4096, 4096)),
        },
        'spamutils.small': {'memory': rounds((100, 200))},
        'import spamutils': {'import': rounds((1.0, 1.07))},
    }
    suspects: dict[str, list[str]] = check_perf.suspects(samples, 5)
    assert suspects == {
        KEY: ['time'],
        both: ['time', 'memory'],
        'import spamutils': ['import'],
    }
    # The verdict on the first measurement alone calls the same ones slow.
    slow: dict[str, int] = {}
    for finding in check_perf.verdict(samples, LABEL, 5):
        if finding.severity == 'slow':
            slow[finding.subject] = slow.get(finding.subject, 0) + 1
    assert slow == {case: len(metrics) for case, metrics in suspects.items()}
    assert check_perf.suspects(samples, 150) == {}


# Required names.


def found(*outcomes: tuple[str, str]) -> list[Finding]:
    """A finding per severity and subject, as one interpreter's verdict."""
    return [
        Finding(severity, LABEL, subject, 'spam')
        for severity, subject in outcomes
    ]


def test_required_name_is_covered_by_an_exact_or_a_labelled_key() -> None:
    findings: list[Finding] = found(
        ('info', 'spamutils.to_int'),
        ('info', 'spamutils.parse_port [default]'),
        ('info', 'spamutils.to_int_or_none'),
    )
    assert (
        check_perf.missing_findings(
            ['spamutils.to_int', 'spamutils.parse_port'], findings, LABEL
        )
        == []
    )


def test_required_name_without_a_case_is_missing() -> None:
    findings: list[Finding] = found(
        ('info', 'spamutils.to_int_or_none'), ('info', 'spamutils.to_int[x]')
    )
    assert check_perf.missing_findings(
        ['spamutils.to_int'], findings, LABEL
    ) == [Finding('missing', LABEL, 'spamutils.to_int', 'no workload case')]


@pytest.mark.parametrize(
    'severity', ['info', 'slow', 'accepted', 'break', 'add']
)
def test_required_name_is_covered_by_a_case_that_was_measured(
    severity: str,
) -> None:
    # One measured case is enough, also next to one that was skipped.
    findings: list[Finding] = found(
        ('skip', 'spamutils.to_int'), (severity, 'spamutils.to_int [default]')
    )
    assert (
        check_perf.missing_findings(['spamutils.to_int'], findings, LABEL)
        == []
    )


def test_required_name_whose_cases_were_all_skipped_is_missing() -> None:
    # The name was required in order to have it measured, and a skip
    # measured nothing.
    findings: list[Finding] = found(
        ('skip', 'spamutils.to_int'),
        ('skip', 'spamutils.to_int [default]'),
        ('info', 'spamutils.to_int_or_none'),
    )
    assert check_perf.missing_findings(
        ['spamutils.to_int'], findings, LABEL
    ) == [
        Finding(
            'missing',
            LABEL,
            'spamutils.to_int',
            'its cases were not measured '
            '(skipped: spamutils.to_int, spamutils.to_int [default])',
        )
    ]


def test_required_names_come_from_a_list_file(tmp_path: pathlib.Path) -> None:
    reach: pathlib.Path = tmp_path / 'reach.json'
    reach.write_text(json.dumps(['spamutils.to_int', 'spamutils.eggs']))
    assert check_perf.required_names(
        ['spamutils.ham', 'spamutils.eggs'], str(reach)
    ) == ['spamutils.ham', 'spamutils.eggs', 'spamutils.to_int']


def test_required_names_come_from_a_probe_object(
    tmp_path: pathlib.Path,
) -> None:
    reach: pathlib.Path = tmp_path / 'reach.json'
    reach.write_text(
        json.dumps({'probe': ['spamutils.to_int'], 'changed': ['x.py']})
    )
    assert check_perf.required_names([], str(reach)) == ['spamutils.to_int']


def test_require_list_of_an_object_wins_over_its_probe_list(
    tmp_path: pathlib.Path,
) -> None:
    reach: pathlib.Path = tmp_path / 'reach.json'
    reach.write_text(
        json.dumps(
            {
                'probe': ['spamutils.net.parse_port', 'spamutils.parse_port'],
                'require': ['spamutils.parse_port'],
            }
        )
    )
    assert check_perf.required_names([], str(reach)) == [
        'spamutils.parse_port'
    ]


def test_empty_require_list_is_not_replaced_by_the_probe_list(
    tmp_path: pathlib.Path,
) -> None:
    reach: pathlib.Path = tmp_path / 'reach.json'
    reach.write_text(json.dumps({'probe': ['spamutils.LIMIT'], 'require': []}))
    assert check_perf.required_names([], str(reach)) == []


def test_required_names_without_a_file() -> None:
    assert check_perf.required_names(['spamutils.ham'], None) == [
        'spamutils.ham'
    ]


@pytest.mark.parametrize(
    'content',
    [
        'not json',
        '{"names": []}',
        '{"probe": "spam"}',
        '{"require": "spam", "probe": ["spamutils.to_int"]}',
        '{"require": [1], "probe": ["spamutils.to_int"]}',
        '[1, 2]',
        '3',
    ],
)
def test_require_file_of_another_shape_is_a_set_up_error(
    tmp_path: pathlib.Path, content: str
) -> None:
    reach: pathlib.Path = tmp_path / 'reach.json'
    reach.write_text(content)
    with pytest.raises(release_trees.SetupError, match=r'reach\.json'):
        check_perf.required_names([], str(reach))


# The child process.


def fake_run_returning(
    seen: list[dict[str, object]], status: int, stdout: str, stderr: str
) -> object:
    def fake_run(
        cmd: list[str],
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 900,
    ) -> subprocess.CompletedProcess[str]:
        seen.append({'cmd': cmd, 'cwd': cwd, 'timeout': timeout})
        return subprocess.CompletedProcess(
            cmd, status, stdout=stdout, stderr=stderr
        )

    return fake_run


def make_probe(tmp_path: pathlib.Path) -> check_perf.Probe:
    return check_perf.Probe(
        python=tmp_path / 'venv/bin/python',
        sites=[tmp_path / 'venv/lib/python3.13/site-packages'],
        names=['spamutils', 'eggs'],
        workload=tmp_path / 'checkout/benchmarks/workload.py',
    )


def test_probe_runs_the_runner_isolated_and_outside_the_checkout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, object]] = []
    monkeypatch.setattr(
        release_trees,
        'run',
        fake_run_returning(seen, 0, '{"mode": "time", "cases": {}}', ''),
    )
    probe: check_perf.Probe = make_probe(tmp_path)
    target: pathlib.Path = tmp_path / 'work/old-3.13'
    assert probe.run(target, 'time') == {'mode': 'time', 'cases': {}}
    assert seen[0]['cmd'] == [
        str(tmp_path / 'venv/bin/python'),
        '-I',
        '-S',
        perf_runner.__file__,
        '--path',
        str(target),
        '--site',
        str(tmp_path / 'venv/lib/python3.13/site-packages'),
        '--package',
        'spamutils',
        '--package',
        'eggs',
        '--workload',
        str(tmp_path / 'checkout/benchmarks/workload.py'),
        '--mode',
        'time',
    ]
    assert seen[0]['cwd'] == target
    assert seen[0]['timeout'] == check_perf.CHILD_TIMEOUT


def test_probe_names_the_cases_of_a_second_measurement(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, object]] = []
    monkeypatch.setattr(
        release_trees,
        'run',
        fake_run_returning(seen, 0, '{"mode": "time", "cases": {}}', ''),
    )
    probe: check_perf.Probe = make_probe(tmp_path)
    target: pathlib.Path = tmp_path / 'work/old-3.13'
    labelled: str = 'spamutils.to_int [default]'
    probe.only([KEY, labelled])(target, 'time')
    # No case named is no option at all, which is what the import run gets.
    probe.only([])(target, 'import')
    probe.run(target, 'time')
    whole: list[str] = typing.cast('list[str]', seen[2]['cmd'])
    assert '--case' not in whole
    assert seen[0]['cmd'] == [*whole, '--case', KEY, '--case', labelled]
    assert seen[1]['cmd'] == [*whole[:-1], 'import']
    assert seen[0]['cwd'] == target


def test_probe_turns_a_failed_child_into_a_set_up_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message: str = 'spamutils imported from /checkout, not from /work/old-3.13'
    monkeypatch.setattr(
        release_trees, 'run', fake_run_returning([], 2, '', message + '\n')
    )
    with pytest.raises(release_trees.SetupError) as raised:
        make_probe(tmp_path).run(tmp_path / 'work/old-3.13', 'memory')
    assert message in str(raised.value)
    assert 'old-3.13' in str(raised.value)
    assert 'memory' in str(raised.value)


# Windows has no SIGKILL, so the number stands without a name there.
SIGKILL: str = ' (SIGKILL)' if hasattr(signal, 'SIGKILL') else ''


@pytest.mark.parametrize(
    ('status', 'stderr', 'reason'),
    [
        (-9, '', f'was killed by signal 9{SIGKILL}: (no output)'),
        (
            -11,
            'spam\neggs\n',
            'was killed by signal 11 (SIGSEGV): spam | eggs',
        ),
        # A number no signal has still has to give a readable reason.
        (-99, '', 'was killed by signal 99: (no output)'),
        (3, '', 'failed with status 3: (no output)'),
        (3, '  \n', 'failed with status 3: (no output)'),
    ],
)
def test_probe_says_why_a_child_failed_and_never_ends_on_a_colon(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    stderr: str,
    reason: str,
) -> None:
    monkeypatch.setattr(
        release_trees, 'run', fake_run_returning([], status, '', stderr)
    )
    with pytest.raises(release_trees.SetupError) as raised:
        make_probe(tmp_path).run(tmp_path / 'work/old-3.13', 'time')
    assert str(raised.value) == f'the time run on old-3.13 {reason}'


@pytest.mark.parametrize('stdout', ['', 'spam', '[1]', '"eggs"'])
def test_probe_refuses_output_that_is_not_a_json_object(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    monkeypatch.setattr(
        release_trees, 'run', fake_run_returning([], 0, stdout, '')
    )
    with pytest.raises(release_trees.SetupError, match='no JSON object'):
        make_probe(tmp_path).run(tmp_path / 'work/new-3.13', 'time')


# The rounds.


class FakeChild:
    """A stand-in for Probe.run that answers from a script."""

    def __init__(
        self,
        imports: dict[str, list[check_perf.Value]] | None = None,
        times: dict[str, list[check_perf.Value]] | None = None,
        exists: dict[str, list[check_perf.Presence]] | None = None,
        accepted: dict[str, list[object]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.imports: dict[str, list[check_perf.Value]] = imports or {}
        self.times: dict[str, list[check_perf.Value]] = times or {}
        # Per side what the next children say about the name of KEY.
        self.exists: dict[str, list[check_perf.Presence]] = exists or {}
        # Per side what the next children read from ACCEPTED. A child
        # without an answer here prints no such key at all.
        self.accepted: dict[str, list[object]] = accepted or {}

    def __call__(self, target: pathlib.Path, mode: str) -> dict[str, object]:
        side: str = target.name
        self.calls.append((side, mode))
        if mode == 'import':
            scripted: list[check_perf.Value] = self.imports.get(side, [])
            return {'import': scripted.pop(0) if scripted else 0.5}
        figure: check_perf.Value = 2.0 if side == 'new' else 1.0
        if mode == 'time' and self.times.get(side):
            figure = self.times[side].pop(0)
        cases: dict[str, object] = {KEY: figure}
        if side == 'new':
            cases['spamutils.shiny'] = figure
        names: dict[str, object] = dict.fromkeys(cases, True)
        if self.exists.get(side):
            names[KEY] = self.exists[side].pop(0)
        answer: dict[str, object] = {'cases': cases, 'names': names}
        if self.accepted.get(side):
            answer['accepted'] = self.accepted[side].pop(0)
        return answer


def make_pair(tmp_path: pathlib.Path) -> release_trees.Pair:
    return release_trees.Pair(
        tmp_path / 'python', '3.13', tmp_path / 'old', tmp_path / 'new'
    )


OLD_FIRST: list[tuple[str, str]] = [
    ('old', 'time'),
    ('new', 'time'),
    ('old', 'time'),
    ('new', 'time'),
    ('old', 'memory'),
    ('new', 'memory'),
    *[('old', 'import'), ('new', 'import')] * 10,
]
NEW_FIRST: list[tuple[str, str]] = [
    (('new' if side == 'old' else 'old'), mode) for side, mode in OLD_FIRST
]


def test_round_takes_turns_with_the_old_tree_first(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild()
    check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=False
    )
    assert child.calls == OLD_FIRST
    assert check_perf.TIME_CHILDREN == 2
    assert check_perf.IMPORT_SAMPLES >= 10


def test_round_takes_turns_with_the_new_tree_first(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild()
    check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=True
    )
    assert child.calls == NEW_FIRST


def test_round_keeps_the_best_time_of_the_children_of_a_side(
    tmp_path: pathlib.Path,
) -> None:
    # The second old child and the first new child landed on a slow core.
    child: FakeChild = FakeChild(times={'old': [1.0, 1.4], 'new': [2.6, 2.0]})
    result: dict[str, dict[str, Round]] = check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=False
    )[0]
    assert result[KEY] == {'time': Round(1.0, 2.0), 'memory': Round(1.0, 2.0)}
    # A case only one side defines has nothing to be compared with.
    absent: check_perf.Value = result['spamutils.shiny']['time'].old
    assert isinstance(absent, str)
    assert result['spamutils.shiny']['time'].new == 2.0


def test_time_child_that_raises_once_is_kept_as_the_error(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        times={'old': [1.0, 1.0], 'new': [2.0, 'OSError: no spam']}
    )
    result: dict[str, dict[str, Round]] = check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=False
    )[0]
    assert result[KEY]['time'] == Round(1.0, 'OSError: no spam')


@pytest.mark.parametrize('new_first', [False, True])
def test_round_keeps_the_best_import_per_side(
    tmp_path: pathlib.Path, new_first: bool
) -> None:
    child: FakeChild = FakeChild(
        imports={
            'old': [0.5, 0.3, 0.4, *[0.6] * 7],
            'new': [0.9, 0.8, 0.7, *[0.95] * 7],
        }
    )
    result: dict[str, dict[str, Round]] = check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=new_first
    )[0]
    assert result['import spamutils'] == {'import': Round(0.3, 0.7)}


def test_import_that_raises_once_is_kept_as_the_error(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        imports={
            'old': [0.5] * 10,
            'new': [0.5, 'ImportError: no eggs', *[0.5] * 8],
        }
    )
    result: dict[str, dict[str, Round]] = check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=False
    )[0]
    assert result['import spamutils'] == {
        'import': Round(0.5, 'ImportError: no eggs')
    }


def round_names(
    tmp_path: pathlib.Path, child: FakeChild
) -> dict[str, check_perf.Existence]:
    """What one round says about the names, the old tree going first."""
    return check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=False
    )[1]


def test_round_reports_whether_the_name_of_a_case_exists(
    tmp_path: pathlib.Path,
) -> None:
    # Two time children and one memory child per side, all of one mind.
    child: FakeChild = FakeChild(exists={'old': [False] * 3})
    names: dict[str, check_perf.Existence] = round_names(tmp_path, child)
    assert names[KEY] == check_perf.Existence(old=False, new=True)
    # The old side never ran this case, so it proved nothing about its name.
    assert names['spamutils.shiny'] == check_perf.Existence(
        old=check_perf.UNREPORTED, new=True
    )
    # The import of the package has no name to look up.
    assert 'import spamutils' not in names


@pytest.mark.parametrize(
    ('reports', 'expected'),
    [
        ([False, False, True], check_perf.DISAGREE),
        ([True, False, False], check_perf.DISAGREE),
        ([False, 'ImportError: six', False], 'ImportError: six'),
        ([True, True, 'ImportError: six'], 'ImportError: six'),
    ],
)
def test_name_is_absent_only_when_every_child_says_so(
    tmp_path: pathlib.Path,
    reports: list[check_perf.Presence],
    expected: str,
) -> None:
    child: FakeChild = FakeChild(exists={'old': reports})
    assert round_names(tmp_path, child)[KEY] == check_perf.Existence(
        old=expected, new=True
    )


def test_agreed_proves_nothing_without_a_report() -> None:
    assert check_perf.agreed([]) == check_perf.UNREPORTED
    assert check_perf.agreed([False]) is False
    assert check_perf.agreed([True, True]) is True


@pytest.mark.parametrize(
    'names',
    [
        None,
        ['spam'],
        {},
        {KEY: None},
        {KEY: 1},
        {KEY: True, 'spamutils.other': True},
    ],
)
def test_round_refuses_names_of_another_shape(
    tmp_path: pathlib.Path, names: object
) -> None:
    def child(target: pathlib.Path, mode: str) -> dict[str, object]:
        answer: dict[str, object] = {'cases': {KEY: 1.0}}
        if names is not None:
            answer['names'] = names
        return answer

    with pytest.raises(release_trees.SetupError, match='no usable names'):
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spam', new_first=False
        )


PAIR: list[str] = ['4.1.4', LOSS]


def test_round_reports_the_accepted_entries_the_children_read(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        accepted={'old': [{KEY: PAIR}] * 3, 'new': [{KEY: PAIR}] * 3}
    )
    assert (
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spamutils', new_first=False
        )[2]
        == TAKEN
    )


def test_round_without_accepted_entries_reports_none(
    tmp_path: pathlib.Path,
) -> None:
    # A workload without ACCEPTED is the normal case.
    child: FakeChild = FakeChild(accepted={'old': [{}] * 3, 'new': [{}] * 3})
    for answering in (child, FakeChild()):
        assert (
            check_perf.measure_round(
                answering,
                make_pair(tmp_path),
                'import spamutils',
                new_first=False,
            )[2]
            == {}
        )


def test_entry_that_one_side_defines_is_kept(tmp_path: pathlib.Path) -> None:
    # A case behind a hasattr check exists on one side only, and so does
    # its entry, because a key of ACCEPTED must be a key of WORKLOAD.
    shiny: str = 'spamutils.shiny'
    child: FakeChild = FakeChild(
        accepted={
            'old': [{KEY: PAIR}] * 3,
            'new': [{KEY: PAIR, shiny: ['4.1.4', 'eggs']}] * 3,
        }
    )
    assert check_perf.measure_round(
        child, make_pair(tmp_path), 'import spamutils', new_first=False
    )[2] == {**TAKEN, shiny: check_perf.Acceptance('4.1.4', 'eggs')}


@pytest.mark.parametrize(
    'other', [['4.1.5', LOSS], ['4.1.4', 'another reason']]
)
def test_children_that_read_another_entry_for_a_case_are_refused(
    tmp_path: pathlib.Path, other: list[str]
) -> None:
    child: FakeChild = FakeChild(
        accepted={'old': [{KEY: PAIR}] * 3, 'new': [{KEY: other}] * 3}
    )
    with pytest.raises(
        release_trees.SetupError, match='disagree on ACCEPTED'
    ) as raised:
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spamutils', new_first=False
        )
    assert KEY in str(raised.value)


@pytest.mark.parametrize(
    'accepted',
    [
        None,
        ['spam'],
        {KEY: None},
        {KEY: 'ab'},
        {KEY: ['4.1.4']},
        {KEY: ['4.1.4', LOSS, 'eggs']},
        {KEY: ['4.1.4', '']},
        {KEY: ['', LOSS]},
        {KEY: [4, LOSS]},
        {KEY: {'release': '4.1.4', 'reason': LOSS}},
    ],
)
def test_round_refuses_accepted_entries_of_another_shape(
    tmp_path: pathlib.Path, accepted: object
) -> None:
    def child(target: pathlib.Path, mode: str) -> dict[str, object]:
        return {
            'cases': {KEY: 1.0},
            'names': {KEY: True},
            'accepted': accepted,
        }

    with pytest.raises(
        release_trees.SetupError, match='no usable accepted entries'
    ):
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spam', new_first=False
        )


def test_measure_keeps_the_accepted_entries_of_every_round(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        accepted={'old': [{KEY: PAIR}] * 9, 'new': [{KEY: PAIR}] * 9}
    )
    measured: check_perf.Measured = check_perf.measure(
        child, make_pair(tmp_path), 'import spamutils', 3
    )
    assert measured.accepted == TAKEN


def test_measure_refuses_rounds_that_read_another_entry(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        accepted={
            'old': [*[{KEY: PAIR}] * 6, *[{KEY: ['4.2.0', LOSS]}] * 3],
            'new': [*[{KEY: PAIR}] * 6, *[{KEY: ['4.2.0', LOSS]}] * 3],
        }
    )
    with pytest.raises(release_trees.SetupError, match='disagree on ACCEPTED'):
        check_perf.measure(child, make_pair(tmp_path), 'import spamutils', 3)


def test_round_refuses_a_run_without_cases(tmp_path: pathlib.Path) -> None:
    # The runner refuses an empty workload itself. A run that reports none
    # all the same has timed nothing, and is not a pass either.
    def child(target: pathlib.Path, mode: str) -> dict[str, object]:
        return {'cases': {}, 'names': {}}

    with pytest.raises(
        release_trees.SetupError, match='the workload defines no cases'
    ):
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spam', new_first=False
        )


@pytest.mark.parametrize(
    'answer',
    [
        {'cases': ['spam']},
        {'cases': {KEY: None}},
        {'cases': {KEY: True}},
        {'mode': 'time'},
    ],
)
def test_round_refuses_cases_of_another_shape(
    tmp_path: pathlib.Path, answer: dict[str, object]
) -> None:
    def child(target: pathlib.Path, mode: str) -> dict[str, object]:
        return answer

    with pytest.raises(release_trees.SetupError, match='time'):
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spam', new_first=False
        )


@pytest.mark.parametrize('answer', [{}, {'import': None}, {'import': True}])
def test_round_refuses_an_import_time_of_another_shape(
    tmp_path: pathlib.Path, answer: dict[str, object]
) -> None:
    def child(target: pathlib.Path, mode: str) -> dict[str, object]:
        if mode == 'import':
            return answer
        return {'cases': {KEY: 1.0}, 'names': {KEY: True}}

    with pytest.raises(release_trees.SetupError, match='import'):
        check_perf.measure_round(
            child, make_pair(tmp_path), 'import spam', new_first=False
        )


def test_measure_collects_one_entry_per_round(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    child: FakeChild = FakeChild(
        imports={'old': [0.5] * 30, 'new': [0.6] * 30}
    )
    measured: check_perf.Measured = check_perf.measure(
        child, make_pair(tmp_path), 'import spamutils', 3
    )
    samples: check_perf.Samples = measured.samples
    assert measured.names == {
        KEY: check_perf.Existence(old=True, new=True),
        'spamutils.shiny': check_perf.Existence(
            old=check_perf.UNREPORTED, new=True
        ),
    }
    assert samples[KEY]['time'] == [Round(1.0, 2.0)] * 3
    assert samples[KEY]['memory'] == [Round(1.0, 2.0)] * 3
    assert samples['import spamutils']['import'] == [Round(0.5, 0.6)] * 3
    assert 'round 3 of 3' in capsys.readouterr().err


@pytest.mark.parametrize(
    ('reports', 'expected'),
    [
        ([False] * 9, False),
        # One child in the last round could not tell.
        ([*[False] * 8, 'ImportError: six'], 'ImportError: six'),
        ([*[False] * 6, *[True] * 3], check_perf.DISAGREE),
    ],
)
def test_measure_needs_every_round_to_prove_a_name_absent(
    tmp_path: pathlib.Path,
    reports: list[check_perf.Presence],
    expected: check_perf.Presence,
) -> None:
    child: FakeChild = FakeChild(exists={'old': reports})
    measured: check_perf.Measured = check_perf.measure(
        child, make_pair(tmp_path), 'import spamutils', 3
    )
    assert measured.names[KEY] == check_perf.Existence(old=expected, new=True)


def test_measure_lets_the_old_tree_go_first_in_odd_rounds_only(
    tmp_path: pathlib.Path,
) -> None:
    # Whatever going first costs or gains, it then lands on each side in
    # turn. With three rounds the old tree still goes first twice.
    child: FakeChild = FakeChild()
    check_perf.measure(child, make_pair(tmp_path), 'import spamutils', 3)
    assert child.calls == [*OLD_FIRST, *NEW_FIRST, *OLD_FIRST]


# The second measurement of a slowdown.

SUBJECT: str = 'import spamutils'
Asked: typing.TypeAlias = list[tuple[str, str, tuple[str, ...]]]


class FakeNarrow:
    """A stand-in for Probe.only that records the cases every child got.

    Without a child to answer for it, a run answers with the cases it was
    asked for and nothing else, the way the runner does.
    """

    def __init__(self, child: check_perf.Run | None = None) -> None:
        self.asked: Asked = []
        self.child: check_perf.Run | None = child

    def __call__(self, cases: typing.Iterable[str]) -> check_perf.Run:
        named: tuple[str, ...] = tuple(cases)

        def run(target: pathlib.Path, mode: str) -> dict[str, object]:
            self.asked.append((target.name, mode, named))
            if self.child is not None:
                return self.child(target, mode)
            if mode == 'import':
                return {'import': 0.5}
            return {
                'cases': dict.fromkeys(named, 1.0),
                'names': dict.fromkeys(named, True),
            }

        return run


def confirmed(
    tmp_path: pathlib.Path,
    narrow: FakeNarrow,
    suspects: dict[str, list[str]],
    count: int = 1,
) -> check_perf.Measured:
    """The second measurement of the suspects, on a fake pair of trees."""
    return check_perf.confirm(narrow, make_pair(tmp_path), count, suspects)


def test_run_without_a_slowdown_measures_nothing_again(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    narrow: FakeNarrow = FakeNarrow()
    assert confirmed(tmp_path, narrow, {}, 3) == check_perf.Measured(
        {}, {}, {}
    )
    assert narrow.asked == []
    assert capsys.readouterr().err == ''


def test_only_the_slow_cases_are_measured_again(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    narrow: FakeNarrow = FakeNarrow(FakeChild())
    measured: check_perf.Measured = confirmed(
        tmp_path, narrow, {KEY: ['time']}, 3
    )
    # Two interleaved time children per tree, and the tree that goes first
    # changes per round. The new tree starts, where the old tree started
    # the first measurement. No memory child and no import, because
    # neither was slow.
    old_first: Asked = [
        (side, 'time', (KEY,)) for side in ('old', 'new', 'old', 'new')
    ]
    new_first: Asked = [
        (side, 'time', (KEY,)) for side in ('new', 'old', 'new', 'old')
    ]
    assert narrow.asked == [*new_first, *old_first, *new_first]
    # The fake child answers with a case nobody asked for. It is left out.
    assert measured.samples == {KEY: {'time': [Round(1.0, 2.0)] * 3}}
    assert measured.names == {KEY: check_perf.Existence(old=True, new=True)}
    assert (
        'perf 3.13: second measurement of 1 case, round 2 of 3'
        in capsys.readouterr().err
    )


def test_mode_of_the_second_measurement_follows_the_metric(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fry: str = 'spamutils.fry [large]'
    port: str = 'spamutils.parse_port'
    narrow: FakeNarrow = FakeNarrow()
    measured: check_perf.Measured = confirmed(
        tmp_path,
        narrow,
        {KEY: ['time'], fry: ['time', 'memory'], port: ['memory']},
        2,
    )
    old_first: Asked = [
        *[(side, 'time', (KEY, fry)) for side in ('old', 'new', 'old', 'new')],
        ('old', 'memory', (fry, port)),
        ('new', 'memory', (fry, port)),
    ]
    new_first: Asked = [
        (('new' if side == 'old' else 'old'), mode, cases)
        for side, mode, cases in old_first
    ]
    assert narrow.asked == [*new_first, *old_first]
    assert measured.samples == {
        KEY: {'time': [Round(1.0, 1.0)] * 2},
        fry: {'time': [Round(1.0, 1.0)] * 2, 'memory': [Round(1.0, 1.0)] * 2},
        port: {'memory': [Round(1.0, 1.0)] * 2},
    }
    assert 'second measurement of 3 cases, round 1 of 2' in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize('count', [1, 2])
def test_second_measurement_of_the_import_names_no_case(
    tmp_path: pathlib.Path, count: int
) -> None:
    child: FakeChild = FakeChild(
        imports={
            'old': [0.5, 0.3, *[0.6] * 8] * count,
            'new': [0.9, 0.7, *[0.95] * 8] * count,
        }
    )
    narrow: FakeNarrow = FakeNarrow(child)
    measured: check_perf.Measured = confirmed(
        tmp_path, narrow, {SUBJECT: ['import']}, count
    )
    old_first: Asked = [('old', 'import', ()), ('new', 'import', ())] * 10
    new_first: Asked = [('new', 'import', ()), ('old', 'import', ())] * 10
    assert narrow.asked == [*new_first, *old_first][: 20 * count]
    assert measured.samples == {SUBJECT: {'import': [Round(0.3, 0.7)] * count}}
    assert measured.names == {}


def test_second_measurement_keeps_the_best_time_of_the_children_of_a_side(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(times={'old': [1.0, 1.4], 'new': [2.6, 2.0]})
    measured: check_perf.Measured = confirmed(
        tmp_path, FakeNarrow(child), {KEY: ['time']}
    )
    assert measured.samples == {KEY: {'time': [Round(1.0, 2.0)]}}


def test_case_that_raises_in_the_second_measurement_keeps_its_error(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        times={'old': [1.0, 1.0], 'new': [2.0, 'OSError: no spam']}
    )
    measured: check_perf.Measured = confirmed(
        tmp_path, FakeNarrow(child), {KEY: ['time']}
    )
    assert measured.samples == {
        KEY: {'time': [Round(1.0, 'OSError: no spam')]}
    }
    # And the verdict makes a break of it, where it was a slowdown.
    first: check_perf.Samples = {KEY: {'time': rounds((1.0, 2.0))}}
    assert [
        finding.severity
        for finding in check_perf.verdict(
            first, LABEL, 5, confirmation=measured.samples
        )
    ] == ['break']


def test_case_the_second_measurement_does_not_answer_for_is_never_dropped(
    tmp_path: pathlib.Path,
) -> None:
    # The fake child answers for KEY and never for this one.
    gone: str = 'spamutils.gone'
    measured: check_perf.Measured = confirmed(
        tmp_path, FakeNarrow(FakeChild()), {KEY: ['memory'], gone: ['memory']}
    )
    assert measured.samples == {
        KEY: {'memory': [Round(1.0, 2.0)]},
        gone: {'memory': [Round(check_perf.ABSENT, check_perf.ABSENT)]},
    }


def test_second_measurement_reports_the_accepted_entries_it_read(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        accepted={'old': [{KEY: PAIR}] * 2, 'new': [{KEY: PAIR}] * 2}
    )
    assert (
        confirmed(tmp_path, FakeNarrow(child), {KEY: ['time']}).accepted
        == TAKEN
    )


def test_second_measurement_reports_what_it_saw_of_a_name(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(exists={'old': [True, False]})
    measured: check_perf.Measured = confirmed(
        tmp_path, FakeNarrow(child), {KEY: ['time']}
    )
    assert measured.names == {
        KEY: check_perf.Existence(old=check_perf.DISAGREE, new=True)
    }


def judged_twice(
    tmp_path: pathlib.Path, child: FakeChild, against: str = ''
) -> tuple[list[Finding], FakeNarrow]:
    """Both measurements through a fake run, three rounds, and the verdict.

    In the first measurement a side gets six time children and three
    memory children. The fake child makes the time of KEY slow unless its
    script says otherwise, so KEY gets six more time children per side.
    """
    narrow: FakeNarrow = FakeNarrow(child)
    measured: check_perf.Measured = check_perf.measure_twice(
        child, narrow, make_pair(tmp_path), SUBJECT, 3, 5
    )
    findings: list[Finding] = check_perf.verdict(
        measured.samples,
        LABEL,
        5,
        measured.names,
        measured.accepted,
        against,
        measured.confirmation,
    )
    return [finding for finding in findings if finding.subject == KEY], narrow


DOUBLE: str = 'time: 1.0 s -> 2.0 s (+100.0%, +100.0%, +100.0%)'
FLOORED_BYTE: str = (
    'memory: 1 B -> 2 B (+100.0%, +100.0%, +100.0%), under the floor of '
    '1024 bytes'
)


def test_fake_run_that_is_slow_twice_gives_a_confirmed_slowdown(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild()
    findings, narrow = judged_twice(tmp_path, child)
    assert findings == [
        Finding(
            'slow',
            LABEL,
            KEY,
            f'{DOUBLE}, confirmed (+100.0%, +100.0%, +100.0%)',
        ),
        Finding('info', LABEL, KEY, FLOORED_BYTE),
    ]
    # Twelve time children for the one slow case, after the whole workload.
    assert len(narrow.asked) == 12
    assert set(narrow.asked) == {
        ('old', 'time', (KEY,)),
        ('new', 'time', (KEY,)),
    }
    assert child.calls[:26] == OLD_FIRST
    assert len(child.calls) == 3 * 26 + 12


@pytest.mark.parametrize(
    ('count', 'first', 'second'),
    [
        (1, ['old'], ['new']),
        (2, ['old', 'new'], ['new', 'old']),
        (3, ['old', 'new', 'old'], ['new', 'old', 'new']),
        (4, ['old', 'new', 'old', 'new'], ['new', 'old', 'new', 'old']),
    ],
)
def test_each_tree_goes_first_as_often_over_both_measurements(
    tmp_path: pathlib.Path, count: int, first: list[str], second: list[str]
) -> None:
    # With an odd number of rounds one tree goes first once more often in
    # a measurement. The second measurement starts with the other tree, so
    # whatever going second costs cannot land on the new tree in both.
    child: FakeChild = FakeChild()
    narrow: FakeNarrow = FakeNarrow(child)
    check_perf.measure_twice(
        child, narrow, make_pair(tmp_path), SUBJECT, count, 5
    )
    # A round of the first measurement is 26 children, and a round of the
    # second is four time children for the one slow case.
    assert [call[0] for call in child.calls[: 26 * count : 26]] == first
    assert [asked[0] for asked in narrow.asked[::4]] == second
    assert len(narrow.asked) == 4 * count
    leaders: list[str] = [*first, *second]
    assert leaders.count('old') == leaders.count('new') == count


def test_fake_run_that_is_slow_once_gives_no_slowdown(
    tmp_path: pathlib.Path,
) -> None:
    # The new tree is as fast as the old one when it is measured again.
    child: FakeChild = FakeChild(
        times={'old': [1.0] * 12, 'new': [*[2.0] * 6, *[1.0] * 6]}
    )
    findings, narrow = judged_twice(tmp_path, child)
    assert findings == [
        Finding(
            'info',
            LABEL,
            KEY,
            DOUBLE + UNCONFIRMED.format('+0.0%, +0.0%, +0.0%'),
        ),
        Finding('info', LABEL, KEY, FLOORED_BYTE),
    ]
    assert len(narrow.asked) == 12
    status: int = check_perf.exit_status(
        findings, fail_on_skip=True, fail_on_warn=True
    )
    assert status == 0


def test_fake_run_that_is_never_slow_is_measured_once(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(times={'old': [1.0] * 6, 'new': [1.0] * 6})
    findings, narrow = judged_twice(tmp_path, child)
    assert [finding.severity for finding in findings] == ['info', 'info']
    assert narrow.asked == []
    assert len(child.calls) == 3 * 26


def test_fake_run_that_raises_when_measured_again_gives_a_break(
    tmp_path: pathlib.Path,
) -> None:
    child: FakeChild = FakeChild(
        times={
            'old': [1.0] * 12,
            'new': [*[2.0] * 6, 2.0, 2.0, 2.0, 'OSError: no spam', 2.0, 2.0],
        }
    )
    findings, _ = judged_twice(tmp_path, child)
    assert findings == [
        Finding(
            'break',
            LABEL,
            KEY,
            'runs on the old release (time: 1.0 s, memory: 1 B), raises on '
            'the new code: OSError: no spam (time in round 2 of 3 of the '
            'second measurement)',
        )
    ]


@pytest.mark.parametrize(
    ('against', 'severity', 'ending'),
    [
        ('4.1.4', 'accepted', f', accepted against 4.1.4: {LOSS}'),
        (
            '4.2.0',
            'slow',
            ', the acceptance against 4.1.4 does not apply to 4.2.0',
        ),
    ],
)
def test_fake_run_of_an_accepted_case_is_measured_again_as_well(
    tmp_path: pathlib.Path, against: str, severity: str, ending: str
) -> None:
    # Nine children per side read the workload in the first measurement
    # and six in the second, and every one of them prints the entry.
    child: FakeChild = FakeChild(
        accepted={'old': [{KEY: PAIR}] * 15, 'new': [{KEY: PAIR}] * 15}
    )
    findings, narrow = judged_twice(tmp_path, child, against)
    assert findings[0] == Finding(
        severity,
        LABEL,
        KEY,
        f'{DOUBLE}, confirmed (+100.0%, +100.0%, +100.0%){ending}',
    )
    assert len(narrow.asked) == 12
    assert child.accepted == {'old': [], 'new': []}


def measured_twice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    first: check_perf.Measured,
    second: check_perf.Measured,
) -> check_perf.Measured:
    """Both measurements of one interpreter, each replaced by its result."""
    seen: list[dict[str, list[str]]] = []

    def fake_measure(
        run: check_perf.Run, pair: release_trees.Pair, subject: str, count: int
    ) -> check_perf.Measured:
        return first

    def fake_confirm(
        narrow: check_perf.Narrow,
        pair: release_trees.Pair,
        count: int,
        suspects: dict[str, list[str]],
    ) -> check_perf.Measured:
        seen.append(suspects)
        return second

    monkeypatch.setattr(check_perf, 'measure', fake_measure)
    monkeypatch.setattr(check_perf, 'confirm', fake_confirm)
    probe: check_perf.Probe = make_probe(tmp_path)
    measured: check_perf.Measured = check_perf.measure_twice(
        probe.run, probe.only, make_pair(tmp_path), SUBJECT, 3, 5
    )
    assert seen == [check_perf.suspects(first.samples, 5)]
    return measured


def test_both_measurements_of_an_interpreter_are_kept_side_by_side(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    port: str = 'spamutils.parse_port'
    first: check_perf.Measured = check_perf.Measured(
        {KEY: {'time': rounds((1.0, 2.0))}, port: {'time': rounds((1, 1))}},
        {
            KEY: check_perf.Existence(old=True, new=True),
            port: check_perf.Existence(old=False, new=True),
        },
        TAKEN,
    )
    second: check_perf.Measured = check_perf.Measured(
        {KEY: {'time': rounds((1.0, 1.0))}},
        {KEY: check_perf.Existence(old=False, new=True)},
        TAKEN,
    )
    measured: check_perf.Measured = measured_twice(
        monkeypatch, tmp_path, first, second
    )
    assert measured.samples == first.samples
    assert measured.confirmation == second.samples
    assert measured.accepted == TAKEN
    assert measured.names == {
        # A name is absent only when every child of both measurements
        # said so, and the second measurement found this one.
        KEY: check_perf.Existence(old=check_perf.DISAGREE, new=True),
        # A case that was not measured again keeps what the first said.
        port: check_perf.Existence(old=False, new=True),
    }


def test_measurements_that_read_another_accepted_entry_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    samples: check_perf.Samples = {KEY: {'time': rounds((1.0, 2.0))}}
    other: check_perf.Accepted = {KEY: check_perf.Acceptance('4.2.0', LOSS)}
    with pytest.raises(release_trees.SetupError, match='disagree on ACCEPTED'):
        measured_twice(
            monkeypatch,
            tmp_path,
            check_perf.Measured(samples, {}, TAKEN),
            check_perf.Measured(samples, {}, other),
        )


# End to end, with real child processes and no network.

TREE: str = """
    def work():
        total = 0
        for number in range({loops}):
            total += number
        return total
"""


def make_tree(root: pathlib.Path, loops: int) -> pathlib.Path:
    """A package named spamlib whose work() runs a loop of the given length."""
    package: pathlib.Path = root / 'spamlib'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(
        textwrap.dedent(TREE).format(loops=loops)
    )
    return root


def make_checkout(tmp_path: pathlib.Path) -> pathlib.Path:
    """A checkout that holds the workload file and nothing to import."""
    checkout: pathlib.Path = tmp_path / 'checkout'
    (checkout / 'benchmarks').mkdir(parents=True)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        textwrap.dedent(
            """
            import spamlib

            WORKLOAD = {'spamlib.work': lambda: spamlib.work()}
            """
        )
    )
    return checkout


def use_trees(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    old: pathlib.Path,
    new: pathlib.Path,
) -> pathlib.Path:
    """Stand in for the set-up, and run the command from a checkout."""

    def fake_set_up(
        args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
    ) -> check_perf.Trees:
        pair: release_trees.Pair = release_trees.Pair(
            pathlib.Path(sys.executable), '9.9', old, new
        )
        # The children are real, and so is what the interpreter answers.
        build: release_trees.Build = release_trees.interpreter_build(
            pair.python
        )
        return check_perf.Trees(
            'the spam release', ['spamlib'], [pair], {'9.9': build}
        )

    monkeypatch.setattr(check_perf, 'set_up', fake_set_up)
    checkout: pathlib.Path = make_checkout(tmp_path)
    monkeypatch.chdir(checkout)
    return checkout


def test_far_slower_new_tree_is_a_slowdown_and_exit_status_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old: pathlib.Path = make_tree(tmp_path / 'old', 2_000)
    new: pathlib.Path = make_tree(tmp_path / 'new', 20_000)
    use_trees(monkeypatch, tmp_path, old, new)
    out: pathlib.Path = tmp_path / 'out.json'
    status: int = check_perf.main(
        [
            '--against',
            '1.0',
            '--workload',
            'benchmarks/workload.py',
            '--rounds',
            '2',
            '--json',
            str(out),
        ]
    )
    printed: str = capsys.readouterr().out
    assert status == 1
    assert (
        'performance of the working tree against the spam release' in printed
    )
    line: str = next(
        line
        for line in printed.splitlines()
        if line.startswith('SLOW     [perf 9.9] spamlib.work: time: ')
    )
    # Two rounds of figures, twice: the slowdown was measured again by
    # real children that ran this one case, and they confirmed it.
    assert re.fullmatch(
        r'.*: time: .* -> .* \(\+[\d.]+%, \+[\d.]+%\), '
        r'confirmed \(\+[\d.]+%, \+[\d.]+%\)',
        line,
    )
    written: dict[str, typing.Any] = json.loads(out.read_text())
    slow: list[tuple[str, str, str]] = [
        (found['source'], found['subject'], found['message'].split(':')[0])
        for found in written['findings']
        if found['severity'] == 'slow'
    ]
    assert ('perf 9.9', 'spamlib.work', 'time') in slow
    samples: dict[str, dict[str, list[dict[str, float]]]] = written['samples'][
        '9.9'
    ]
    timings: list[dict[str, float]] = samples['spamlib.work']['time']
    # Two rounds, so each tree goes first once.
    assert len(timings) == 2
    # Ten times the loop: every round is several times slower, far from noise.
    assert all(timing['new'] > 4 * timing['old'] for timing in timings)
    assert len(samples['spamlib.work']['memory']) == 2
    assert len(samples['import spamlib']['import']) == 2
    second: list[dict[str, float]] = written['confirmation']['9.9'][
        'spamlib.work'
    ]['time']
    assert len(second) == 2
    assert all(timing['new'] > 4 * timing['old'] for timing in second)
    assert written['names'] == {
        '9.9': {'spamlib.work': {'old': True, 'new': True}}
    }
    # The workload has no ACCEPTED, which is the normal case.
    assert written['accepted'] == {'9.9': {}}


def test_same_tree_twice_is_no_slowdown_and_exit_status_0(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old: pathlib.Path = make_tree(tmp_path / 'old', 2_000)
    new: pathlib.Path = make_tree(tmp_path / 'new', 2_000)
    use_trees(monkeypatch, tmp_path, old, new)
    # The threshold is wide because two runs of the same code differ by a
    # few percent on a busy machine, and a test must not depend on that.
    status: int = check_perf.main(
        [
            '--against',
            '1.0',
            '--workload',
            'benchmarks/workload.py',
            '--threshold',
            '100',
            '--rounds',
            '1',
        ]
    )
    printed: str = capsys.readouterr().out
    assert status == 0
    assert 'SLOW' not in printed
    assert 'INFO     [perf 9.9] spamlib.work: time: ' in printed
    assert 'INFO     [perf 9.9] spamlib.work: memory: ' in printed
    assert 'INFO     [perf 9.9] import spamlib: time: ' in printed
    assert '0 breaks, 0 slowdowns, 0 missing' in printed


OLD_RELEASE: str = """
    def work():
        return sum(range(2_000))


    def fry():
        # The new wheel dropped this dependency, so the venv lacks it.
        import six

        return six.text_type('spam')
"""

NEW_CODE: str = """
    def work():
        return sum(range(2_000))


    def fry():
        return str('spam')


    def shiny():
        return 'eggs'
"""

UNPROVEN: str = """
    import spamlib

    WORKLOAD = {
        'spamlib.work': lambda: spamlib.work(),
        'spamlib.fry': lambda: spamlib.fry(),
        'spamlib.shiny': lambda: spamlib.shiny(),
    }
"""


def write_tree(root: pathlib.Path, source: str) -> pathlib.Path:
    package: pathlib.Path = root / 'spamlib'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(textwrap.dedent(source))
    return root


def test_case_the_old_release_cannot_run_is_skipped_and_not_an_addition(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old: pathlib.Path = write_tree(tmp_path / 'old', OLD_RELEASE)
    new: pathlib.Path = write_tree(tmp_path / 'new', NEW_CODE)
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, old, new)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        textwrap.dedent(UNPROVEN)
    )
    out: pathlib.Path = tmp_path / 'out.json'
    argv: list[str] = [
        *ARGV,
        '--threshold',
        '100',
        '--rounds',
        '1',
        '--require',
        'spamlib.fry',
        '--require',
        'spamlib.shiny',
        '--json',
        str(out),
    ]
    assert check_perf.main(argv) == 1
    printed: str = capsys.readouterr().out
    # Both cases raise a "missing" kind of error on the old release. Only
    # the one whose name the old release lacks is an addition.
    assert (
        'SKIP     [perf 9.9] spamlib.fry: could not run on the old release: '
        "ModuleNotFoundError: No module named 'six' "
        '(time in round 1 of 1, memory in round 1 of 1)\n'
    ) in printed
    assert (
        'ADD      [perf 9.9] spamlib.shiny: not in the old release, '
        in printed
    )
    # A required name that was skipped was not measured. The proven
    # addition was, on the new code.
    assert (
        'MISSING  [perf 9.9] spamlib.fry: its cases were not measured '
        '(skipped: spamlib.fry)\n'
    ) in printed
    assert 'MISSING  [perf 9.9] spamlib.shiny' not in printed
    assert '1 missing, 1 skipped, 0 accepted, 1 additions' in printed
    assert json.loads(out.read_text())['names'] == {
        '9.9': {
            'spamlib.work': {'old': True, 'new': True},
            'spamlib.fry': {'old': True, 'new': True},
            'spamlib.shiny': {'old': False, 'new': True},
        }
    }


def test_workload_without_cases_exits_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The import of the package alone would pass every other check and
    # leave one line of import time, with exit status 0.
    tree: pathlib.Path = make_tree(tmp_path / 'tree', 10)
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, tree, tree)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        'import spamlib\n\nWORKLOAD = {}\n'
    )
    assert check_perf.main(ARGV) == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'check could not run: ' in captured.err
    assert 'the workload defines no cases' in captured.err


def test_workload_that_does_not_load_keeps_the_line_in_the_reason(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree: pathlib.Path = make_tree(tmp_path / 'tree', 10)
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, tree, tree)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        "import spamlib\n\nWORKLOAD = {'spamlib.work': spamlib.fry}\n"
    )
    assert check_perf.main(ARGV) == 2
    assert (
        "did not load, line 3: AttributeError: module 'spamlib' has no "
        "attribute 'fry'"
    ) in capsys.readouterr().err


ACCEPTING: str = """
    import spamlib

    WORKLOAD = {'spamlib.work': lambda: spamlib.work()}
    ACCEPTED = {'spamlib.work': ('v1.0', 'ten times the loop, on purpose')}
"""


def test_accepted_slowdown_of_a_real_run_exits_0(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old: pathlib.Path = make_tree(tmp_path / 'old', 2_000)
    new: pathlib.Path = make_tree(tmp_path / 'new', 20_000)
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, old, new)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        textwrap.dedent(ACCEPTING)
    )
    out: pathlib.Path = tmp_path / 'out.json'
    # Ten times the loop is far over a threshold that noise on the import
    # of the same file never reaches.
    argv: list[str] = [
        '--against',
        '1.0',
        '--workload',
        'benchmarks/workload.py',
        '--threshold',
        '100',
        '--rounds',
        '1',
        '--fail-on-skip',
        '--fail-on-warn',
        '--json',
        str(out),
    ]
    assert check_perf.main(argv) == 0
    printed: str = capsys.readouterr().out
    assert 'ACCEPTED [perf 9.9] spamlib.work: time: ' in printed
    # An accepted slowdown is measured a second time like any other.
    assert (
        '%), accepted against v1.0: ten times the loop, on purpose\n'
        in printed
    )
    assert '%), confirmed (+' in printed
    assert 'SLOW' not in printed
    assert '0 slowdowns, 0 missing, 0 skipped, 1 accepted' in printed
    written: dict[str, typing.Any] = json.loads(out.read_text())
    assert written['accepted'] == {
        '9.9': {
            'spamlib.work': {
                'release': 'v1.0',
                'reason': 'ten times the loop, on purpose',
            }
        }
    }
    assert [found['severity'] for found in written['findings']] == [
        'accepted',
        'info',
        'info',
    ]


SLOW_TO_IMPORT: str = 'import time\n\ntime.sleep(0.02)\n'
ACCEPTING_IMPORT: str = """
    import spamlib

    WORKLOAD = {'spamlib.work': lambda: spamlib.work()}
    ACCEPTED = {'import spamlib': ('v1.0', 'loads its tables at import')}
"""
REAL_ARGV: list[str] = [
    '--against',
    '1.0',
    '--workload',
    'benchmarks/workload.py',
    '--threshold',
    '100',
    '--rounds',
    '1',
    '--fail-on-skip',
    '--fail-on-warn',
]


def slow_to_import(root: pathlib.Path) -> pathlib.Path:
    """A spamlib tree that sleeps 20 milliseconds when it is imported."""
    tree: pathlib.Path = make_tree(root, 2_000)
    init: pathlib.Path = tree / 'spamlib' / '__init__.py'
    init.write_text(SLOW_TO_IMPORT + init.read_text())
    return tree


def test_slower_import_of_a_real_run_exits_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old: pathlib.Path = make_tree(tmp_path / 'old', 2_000)
    new: pathlib.Path = slow_to_import(tmp_path / 'new')
    use_trees(monkeypatch, tmp_path, old, new)
    # 20 milliseconds on an import of well under one is far over a
    # threshold that noise on the same loop never reaches.
    assert check_perf.main(REAL_ARGV) == 1
    printed: str = capsys.readouterr().out
    assert 'SLOW     [perf 9.9] import spamlib: time: ' in printed
    assert '1 slowdowns, 0 missing, 0 skipped, 0 accepted' in printed


def test_accepted_slower_import_of_a_real_run_exits_0(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old: pathlib.Path = make_tree(tmp_path / 'old', 2_000)
    new: pathlib.Path = slow_to_import(tmp_path / 'new')
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, old, new)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        textwrap.dedent(ACCEPTING_IMPORT)
    )
    out: pathlib.Path = tmp_path / 'out.json'
    assert check_perf.main([*REAL_ARGV, '--json', str(out)]) == 0
    printed: str = capsys.readouterr().out
    assert 'ACCEPTED [perf 9.9] import spamlib: time: ' in printed
    assert '%), confirmed (+' in printed
    assert '%), accepted against v1.0: loads its tables at import\n' in printed
    assert 'SLOW' not in printed
    assert '0 slowdowns, 0 missing, 0 skipped, 1 accepted' in printed
    written: dict[str, typing.Any] = json.loads(out.read_text())
    assert written['accepted'] == {
        '9.9': {
            'import spamlib': {
                'release': 'v1.0',
                'reason': 'loads its tables at import',
            }
        }
    }


def test_accepted_entry_for_an_unknown_case_exits_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree: pathlib.Path = make_tree(tmp_path / 'tree', 10)
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, tree, tree)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        'import spamlib\n\n'
        "WORKLOAD = {'spamlib.work': spamlib.work}\n"
        "ACCEPTED = {'spamlib.fry': ('1.0', 'spam')}\n"
    )
    assert check_perf.main(ARGV) == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'check could not run: ' in captured.err
    assert "ACCEPTED key 'spamlib.fry' is not a key of WORKLOAD" in (
        captured.err
    )


# The command.


def test_parse_args_defaults() -> None:
    args: argparse.Namespace = check_perf.parse_args(
        ['--against', '4.1.0', '--workload', 'benchmarks/workload.py']
    )
    assert args.against == '4.1.0'
    assert args.workload == 'benchmarks/workload.py'
    assert args.source == 'auto'
    assert args.tag is None
    assert args.python is None
    assert args.require == []
    assert args.require_file is None
    assert args.threshold == 5
    assert args.rounds == 3
    assert args.json is None
    assert args.keep is False
    assert args.fail_on_skip is False
    assert args.fail_on_warn is False


def test_parse_args_takes_every_option() -> None:
    args: argparse.Namespace = check_perf.parse_args(
        [
            '--against',
            '4.1.0',
            '--workload',
            'w.py',
            '--from',
            'tag',
            '--tag',
            'v4.1.0',
            '--python',
            '3.10',
            '--python',
            '3.14',
            '--require',
            'spamutils.to_int',
            '--require',
            'spamutils.eggs',
            '--require-file',
            'reach.json',
            '--threshold',
            '7.5',
            '--rounds',
            '5',
            '--json',
            'out.json',
            '--keep',
            '--fail-on-skip',
            '--fail-on-warn',
        ]
    )
    assert args.fail_on_skip is True
    assert args.fail_on_warn is True
    assert args.source == 'tag'
    assert args.tag == 'v4.1.0'
    assert args.python == ['3.10', '3.14']
    assert args.require == ['spamutils.to_int', 'spamutils.eggs']
    assert args.require_file == 'reach.json'
    assert args.threshold == 7.5
    assert args.rounds == 5
    assert args.json == 'out.json'
    assert args.keep is True


@pytest.mark.parametrize(
    'extra',
    [
        ['--rounds', '0'],
        ['--rounds', 'spam'],
        ['--threshold', '-1'],
        ['--threshold', 'nan'],
        ['--from', 'eggs'],
    ],
)
def test_parse_args_refuses_values_that_measure_nothing(
    extra: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        check_perf.parse_args(
            ['--against', '4.1.0', '--workload', 'w.py', *extra]
        )
    assert raised.value.code == 2
    assert extra[0] in capsys.readouterr().err


@pytest.mark.parametrize('argv', [['--against', '4.1.0'], ['--workload', 'w']])
def test_against_and_workload_are_required(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        check_perf.parse_args(argv)
    assert raised.value.code == 2
    assert 'required' in capsys.readouterr().err


def synthetic(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    samples: check_perf.Samples,
    versions: tuple[str, ...] = ('3.13',),
    names: check_perf.Names | None = None,
    per_version: dict[str, check_perf.Samples] | None = None,
    accepted: check_perf.Accepted | None = None,
    second: check_perf.Samples | None = None,
    asked: list[dict[str, list[str]]] | None = None,
) -> list[pathlib.Path]:
    """Replace the set-up and the measuring, so main runs on given samples.

    Every version gets the same samples, unless per_version names its own.
    The second measurement of a slowdown repeats the figures of the first,
    unless second holds its own, and asked collects what was measured again.
    """
    works: list[pathlib.Path] = []

    def fake_confirm(
        narrow: check_perf.Narrow,
        pair: release_trees.Pair,
        rounds: int,
        suspects: dict[str, list[str]],
    ) -> check_perf.Measured:
        if asked is not None:
            asked.append(suspects)
        mine: check_perf.Samples = (per_version or {}).get(
            pair.version, samples
        )
        repeated: check_perf.Samples = {
            case: {metric: mine[case][metric] for metric in metrics}
            for case, metrics in suspects.items()
        }
        if second is not None:
            repeated = {
                case: second[case] for case in suspects if case in second
            }
        return check_perf.Measured(repeated, {}, {})

    def fake_set_up(
        args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
    ) -> check_perf.Trees:
        works.append(work)
        pairs: list[release_trees.Pair] = [
            release_trees.Pair(
                work / 'python', version, work / 'old', work / 'new'
            )
            for version in versions
        ]
        builds: dict[str, release_trees.Build] = {
            version: dataclasses.replace(NATIVE, version=f'{version}.1')
            for version in versions
        }
        return check_perf.Trees(
            'PyPI spamutils==4.1.0', ['spamutils'], pairs, builds
        )

    def fake_measure(
        run: check_perf.Run,
        pair: release_trees.Pair,
        subject: str,
        rounds: int,
    ) -> check_perf.Measured:
        assert subject == 'import spamutils'
        mine: check_perf.Samples = (per_version or {}).get(
            pair.version, samples
        )
        return check_perf.Measured(mine, names or {}, accepted or {})

    monkeypatch.setattr(check_perf, 'set_up', fake_set_up)
    monkeypatch.setattr(check_perf, 'measure', fake_measure)
    monkeypatch.setattr(check_perf, 'confirm', fake_confirm)
    monkeypatch.chdir(make_checkout(tmp_path))
    return works


ARGV: list[str] = [
    '--against',
    '4.1.0',
    '--workload',
    'benchmarks/workload.py',
]
QUIET: check_perf.Samples = {
    KEY: {'time': [Round(1e-6, 1e-6)], 'memory': [Round(512, 512)]}
}


def test_main_without_a_slowdown_exits_0(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    works: list[pathlib.Path] = synthetic(monkeypatch, tmp_path, QUIET)
    assert check_perf.main(ARGV) == 0
    printed: str = capsys.readouterr().out
    assert printed.splitlines()[0] == (
        'performance of the working tree against PyPI spamutils==4.1.0'
    )
    assert printed.splitlines()[-1] == (
        '0 breaks, 0 slowdowns, 0 missing, 0 skipped, 0 accepted, '
        '0 additions, 2 measured without a slowdown'
    )
    # The work directory is removed unless --keep asks for it.
    assert not works[0].exists()


@pytest.mark.parametrize(
    ('new', 'severity'),
    [
        (2e-6, 'SLOW'),
        ('TypeError: boom', 'BREAK'),
    ],
)
def test_main_with_a_slowdown_or_a_break_exits_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    new: check_perf.Value,
    severity: str,
) -> None:
    samples: check_perf.Samples = {KEY: {'time': [Round(1e-6, new)]}}
    synthetic(monkeypatch, tmp_path, samples)
    assert check_perf.main(ARGV) == 1
    assert f'{severity:8} [perf 3.13] {KEY}: ' in capsys.readouterr().out


SKIPPED: check_perf.Samples = {
    KEY: {'time': [Round('ValueError: spam', 'ValueError: spam')]},
    'spamutils.parse_port': {'time': [Round(1e-6, 1e-6)]},
}


def test_main_with_a_skip_exits_0_without_the_flag(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    synthetic(monkeypatch, tmp_path, SKIPPED)
    assert check_perf.main(ARGV) == 0
    assert f'SKIP     [perf 3.13] {KEY}: ' in capsys.readouterr().out


def test_main_with_a_skip_exits_1_with_fail_on_skip(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A case that was skipped was not measured, and a check that did not
    # run is never a pass.
    synthetic(monkeypatch, tmp_path, SKIPPED)
    assert check_perf.main([*ARGV, '--fail-on-skip']) == 1
    printed: str = capsys.readouterr().out
    assert f'SKIP     [perf 3.13] {KEY}: ' in printed
    assert '0 missing, 1 skipped' in printed


def test_main_with_a_required_name_that_was_skipped_exits_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Without --fail-on-skip as well: the name was required in order to
    # have it measured.
    synthetic(monkeypatch, tmp_path, SKIPPED)
    assert check_perf.main([*ARGV, '--require', KEY]) == 1
    printed: str = capsys.readouterr().out
    assert (
        f'MISSING  [perf 3.13] {KEY}: its cases were not measured '
        f'(skipped: {KEY})\n'
    ) in printed
    assert '1 missing, 1 skipped' in printed


def test_main_wants_a_required_name_measured_on_every_python(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A case that ran on one Python says nothing about the other.
    synthetic(
        monkeypatch,
        tmp_path,
        QUIET,
        versions=('3.10', '3.14'),
        per_version={'3.14': SKIPPED},
    )
    assert check_perf.main([*ARGV, '--require', KEY]) == 1
    printed: str = capsys.readouterr().out
    assert (
        f'MISSING  [perf 3.14] {KEY}: its cases were not measured' in printed
    )
    assert 'MISSING  [perf 3.10]' not in printed
    assert '1 missing, 1 skipped' in printed


@pytest.mark.parametrize(
    ('names', 'status', 'line'),
    [
        (
            {KEY: check_perf.Existence(old=False, new=True)},
            0,
            f'ADD      [perf 3.13] {KEY}: not in the old release, ',
        ),
        (
            {KEY: check_perf.Existence(old=True, new=True)},
            1,
            f'MISSING  [perf 3.13] {KEY}: its cases were not measured',
        ),
    ],
)
def test_main_takes_only_a_proven_addition_as_a_measured_required_name(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    names: check_perf.Names,
    status: int,
    line: str,
) -> None:
    error: str = "AttributeError: module 'spamutils' has no attribute 'to_int'"
    samples: check_perf.Samples = {KEY: {'time': [Round(error, 1e-6)]}}
    synthetic(monkeypatch, tmp_path, samples, names=names)
    assert check_perf.main([*ARGV, '--require', KEY]) == status
    assert line in capsys.readouterr().out


DOUBLED: check_perf.Samples = {KEY: {'time': [Round(1e-6, 2e-6)]}}
DOUBLED_ONCE: str = f'[perf 3.13] {KEY}: time: 1.0 us -> 2.0 us (+100.0%)'
DOUBLED_LINE: str = f'{DOUBLED_ONCE}, confirmed (+100.0%)'
TRADE: str = 'trades time for memory, #12'
LEVEL: check_perf.Samples = {KEY: {'time': [Round(1e-6, 1e-6)]}}
LEVEL_LINE: str = (
    f'{DOUBLED_ONCE}, not confirmed by a second measurement (+0.0%)'
)


def test_main_measures_a_slowdown_again_and_reports_both(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[dict[str, list[str]]] = []
    samples: check_perf.Samples = {
        **DOUBLED,
        'spamutils.parse_port': QUIET[KEY],
        'spamutils.boom': {'time': [Round(1e-6, 'TypeError: boom')]},
    }
    synthetic(monkeypatch, tmp_path, samples, asked=asked)
    assert check_perf.main(ARGV) == 1
    printed: str = capsys.readouterr().out
    assert f'SLOW     {DOUBLED_LINE}\n' in printed
    assert '1 slowdowns' in printed
    # Only the case with the slowdown, and only its slow metric.
    assert asked == [{KEY: ['time']}]


def test_main_without_a_slowdown_measures_nothing_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, list[str]]] = []
    synthetic(monkeypatch, tmp_path, QUIET, asked=asked)
    assert check_perf.main(ARGV) == 0
    assert asked == [{}]


@pytest.mark.parametrize(
    'flags', [[], ['--fail-on-skip', '--fail-on-warn', '--require', KEY]]
)
def test_main_with_a_slowdown_that_is_not_confirmed_exits_0(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    synthetic(monkeypatch, tmp_path, DOUBLED, second=LEVEL)
    assert check_perf.main([*ARGV, *flags]) == 0
    printed: str = capsys.readouterr().out
    assert f'INFO     {LEVEL_LINE}\n' in printed
    assert printed.splitlines()[-1] == (
        '0 breaks, 0 slowdowns, 0 missing, 0 skipped, 0 accepted, '
        '0 additions, 1 measured without a slowdown'
    )


def test_main_with_an_accepted_slowdown_that_is_not_confirmed_accepts_nothing(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('4.1.0', TRADE)
    }
    synthetic(monkeypatch, tmp_path, DOUBLED, accepted=accepted, second=LEVEL)
    assert check_perf.main(ARGV) == 0
    printed: str = capsys.readouterr().out
    assert f'INFO     {LEVEL_LINE}\n' in printed
    assert 'ACCEPTED' not in printed
    assert 'no longer needed' not in printed
    assert '0 slowdowns, 0 missing, 0 skipped, 0 accepted' in printed


def test_main_with_a_break_in_the_second_measurement_exits_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    second: check_perf.Samples = {
        KEY: {'time': [Round(1e-6, 'OSError: no spam')]}
    }
    synthetic(monkeypatch, tmp_path, DOUBLED, second=second)
    assert check_perf.main(ARGV) == 1
    assert (
        f'BREAK    [perf 3.13] {KEY}: runs on the old release (time: '
        '1.0 us), raises on the new code: OSError: no spam (time in round '
        '1 of 1 of the second measurement)\n'
    ) in capsys.readouterr().out


def test_main_writes_the_second_measurement_to_the_json_next_to_the_first(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synthetic(
        monkeypatch,
        tmp_path,
        DOUBLED,
        versions=('3.10', '3.14'),
        per_version={'3.14': QUIET},
        second=LEVEL,
    )
    out: pathlib.Path = tmp_path / 'out.json'
    assert check_perf.main([*ARGV, '--json', str(out)]) == 0
    written: dict[str, typing.Any] = json.loads(out.read_text())
    assert written['samples']['3.10'] == {
        KEY: {'time': [{'old': 1e-6, 'new': 2e-6}]}
    }
    assert written['confirmation'] == {
        '3.10': {KEY: {'time': [{'old': 1e-6, 'new': 1e-6}]}},
        # Nothing was slow on this Python, so nothing was measured again.
        '3.14': {},
    }


def test_main_with_a_slowdown_that_was_not_measured_again_exits_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    synthetic(monkeypatch, tmp_path, DOUBLED, second={})
    assert check_perf.main(ARGV) == 2
    error: str = capsys.readouterr().err
    assert 'check could not run: ' in error
    assert 'was not measured a second time' in error
    assert 'Traceback' not in error


@pytest.mark.parametrize(
    'flags',
    [
        [],
        ['--fail-on-skip'],
        ['--fail-on-warn'],
        ['--fail-on-skip', '--fail-on-warn'],
    ],
)
def test_main_with_an_accepted_slowdown_exits_0(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('4.1.0', TRADE)
    }
    synthetic(monkeypatch, tmp_path, DOUBLED, accepted=accepted)
    # The name is required as well: an accepted loss was measured.
    assert check_perf.main([*ARGV, *flags, '--require', KEY]) == 0
    printed: str = capsys.readouterr().out
    assert (
        f'ACCEPTED {DOUBLED_LINE}, accepted against 4.1.0: {TRADE}\n'
    ) in printed
    assert printed.splitlines()[-1] == (
        '0 breaks, 0 slowdowns, 0 missing, 0 skipped, 1 accepted, '
        '0 additions, 0 measured without a slowdown'
    )


def test_main_with_an_acceptance_against_another_release_exits_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('4.0.9', TRADE)
    }
    synthetic(monkeypatch, tmp_path, DOUBLED, accepted=accepted)
    assert check_perf.main(ARGV) == 1
    printed: str = capsys.readouterr().out
    assert (
        f'SLOW     {DOUBLED_LINE}, the acceptance against 4.0.9 does not '
        'apply to 4.1.0\n'
    ) in printed
    assert '1 slowdowns, 0 missing, 0 skipped, 0 accepted' in printed


def test_main_compares_the_release_of_against_and_never_the_tag(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('4.1.0', TRADE)
    }
    synthetic(monkeypatch, tmp_path, DOUBLED, accepted=accepted)
    argv: list[str] = [
        '--against',
        'v4.1.0',
        '--workload',
        'benchmarks/workload.py',
        '--tag',
        'release-4.1.0',
    ]
    assert check_perf.main(argv) == 0
    assert f'ACCEPTED {DOUBLED_LINE}, accepted' in capsys.readouterr().out


def test_main_says_when_an_acceptance_is_no_longer_needed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('4.1.0', TRADE)
    }
    synthetic(monkeypatch, tmp_path, QUIET, accepted=accepted)
    assert check_perf.main(ARGV) == 0
    assert (
        f'INFO     [perf 3.13] {KEY}: no metric was slow in this run, so '
        'the acceptance against 4.1.0 is no longer needed on this Python\n'
    ) in capsys.readouterr().out


def test_main_writes_the_accepted_entries_of_every_python_to_the_json(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted: check_perf.Accepted = {
        KEY: check_perf.Acceptance('4.1.0', TRADE)
    }
    synthetic(
        monkeypatch,
        tmp_path,
        DOUBLED,
        versions=('3.10', '3.14'),
        accepted=accepted,
    )
    out: pathlib.Path = tmp_path / 'out.json'
    assert check_perf.main([*ARGV, '--json', str(out)]) == 0
    written: dict[str, typing.Any] = json.loads(out.read_text())
    assert written['accepted'] == {
        version: {KEY: {'release': '4.1.0', 'reason': TRADE}}
        for version in ('3.10', '3.14')
    }
    assert [found['severity'] for found in written['findings']] == [
        'accepted',
        'accepted',
    ]


@pytest.mark.parametrize(
    ('severity', 'fail_on_skip', 'fail_on_warn', 'status'),
    [
        ('info', False, False, 0),
        ('info', True, True, 0),
        ('add', True, True, 0),
        ('accepted', False, False, 0),
        ('accepted', True, False, 0),
        ('accepted', False, True, 0),
        ('accepted', True, True, 0),
        ('skip', False, False, 0),
        ('skip', False, True, 0),
        ('skip', True, False, 1),
        ('warn', False, False, 0),
        ('warn', True, False, 0),
        ('warn', False, True, 1),
        ('break', False, False, 1),
        ('slow', False, False, 1),
        ('missing', False, False, 1),
    ],
)
def test_exit_status_follows_the_findings_and_the_two_flags(
    severity: str, fail_on_skip: bool, fail_on_warn: bool, status: int
) -> None:
    findings: list[Finding] = [
        Finding('info', LABEL, 'spamutils.parse_port', 'spam'),
        Finding(severity, LABEL, KEY, 'spam'),
    ]
    assert (
        check_perf.exit_status(
            findings, fail_on_skip=fail_on_skip, fail_on_warn=fail_on_warn
        )
        == status
    )


def test_exit_status_without_findings_is_0() -> None:
    assert (
        check_perf.exit_status([], fail_on_skip=True, fail_on_warn=True) == 0
    )


@pytest.mark.parametrize(
    ('flags', 'status'),
    [([], 0), (['--fail-on-skip'], 0), (['--fail-on-warn'], 1)],
)
def test_main_with_a_warning_exits_1_with_fail_on_warn(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    status: int,
) -> None:
    # Nothing in this check gives a warning today, so one is planted.
    def warned(
        samples: check_perf.Samples,
        label: str,
        threshold: float,
        names: check_perf.Names | None = None,
        accepted: check_perf.Accepted | None = None,
        against: str = '',
        confirmation: check_perf.Samples | None = None,
    ) -> list[Finding]:
        return [Finding('warn', label, KEY, 'spam')]

    synthetic(monkeypatch, tmp_path, QUIET)
    monkeypatch.setattr(check_perf, 'verdict', warned)
    assert check_perf.main([*ARGV, *flags]) == status
    assert f'WARN     [perf 3.13] {KEY}: spam\n' in capsys.readouterr().out


def test_help_and_usage_name_the_two_fail_flags_side_by_side(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        check_perf.parse_args(['--help'])
    printed: str = ' '.join(capsys.readouterr().out.split())
    assert '[--fail-on-skip] [--fail-on-warn]' in printed
    assert 'exit with status 1 when a finding is a warning' in printed
    assert '[--fail-on-skip] [--fail-on-warn]' in ' '.join(
        (check_perf.__doc__ or '').split()
    )


def test_fail_on_skip_without_a_skip_exits_0(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synthetic(monkeypatch, tmp_path, QUIET)
    assert check_perf.main([*ARGV, '--fail-on-skip']) == 0


def test_main_with_a_required_name_without_a_case_exits_1(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    synthetic(monkeypatch, tmp_path, QUIET)
    reach: pathlib.Path = tmp_path / 'reach.json'
    reach.write_text(json.dumps({'probe': ['spamutils.parse_port']}))
    argv: list[str] = [
        *ARGV,
        '--require',
        KEY,
        '--require-file',
        str(reach),
    ]
    assert check_perf.main(argv) == 1
    printed: str = capsys.readouterr().out
    assert (
        'MISSING  [perf 3.13] spamutils.parse_port: no workload case\n'
        in printed
    )
    assert f'MISSING  [perf 3.13] {KEY}' not in printed
    assert '0 slowdowns, 1 missing' in printed


def test_main_reports_every_python_and_writes_the_json(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples: check_perf.Samples = {KEY: {'time': [Round(1e-6, 2e-6)]}}
    synthetic(
        monkeypatch,
        tmp_path,
        samples,
        versions=('3.10', '3.14'),
        names={KEY: check_perf.Existence(old=True, new=True)},
    )
    out: pathlib.Path = tmp_path / 'out.json'
    assert check_perf.main([*ARGV, '--json', str(out)]) == 1
    printed: str = capsys.readouterr().out
    assert f'SLOW     [perf 3.10] {KEY}: ' in printed
    assert f'SLOW     [perf 3.14] {KEY}: ' in printed
    written: dict[str, object] = json.loads(out.read_text())
    assert written['findings'] == [
        {
            'severity': 'slow',
            'source': f'perf {version}',
            'subject': KEY,
            'message': 'time: 1.0 us -> 2.0 us (+100.0%), confirmed (+100.0%)',
        }
        for version in ('3.10', '3.14')
    ]
    assert written['samples'] == {
        version: {KEY: {'time': [{'old': 1e-6, 'new': 2e-6}]}}
        for version in ('3.10', '3.14')
    }
    # The second measurement has the shape of the first.
    assert written['confirmation'] == written['samples']
    assert list(written) == [
        'interpreters',
        'findings',
        'samples',
        'confirmation',
        'names',
        'accepted',
    ]
    assert written['names'] == {
        version: {KEY: {'old': True, 'new': True}}
        for version in ('3.10', '3.14')
    }
    assert written['accepted'] == {'3.10': {}, '3.14': {}}


def test_main_that_cannot_write_the_json_reports_and_exits_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    synthetic(monkeypatch, tmp_path, QUIET)
    out: pathlib.Path = tmp_path / 'no-such-directory' / 'out.json'
    assert check_perf.main([*ARGV, '--json', str(out)]) == 2
    captured = capsys.readouterr()
    # The run took minutes, so its findings are printed all the same.
    assert '2 measured without a slowdown' in captured.out
    assert f'could not write {out}: ' in captured.err


def test_main_without_the_workload_file_exits_2_before_any_set_up(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    works: list[pathlib.Path] = synthetic(monkeypatch, tmp_path, QUIET)
    argv: list[str] = ['--against', '4.1.0', '--workload', 'nowhere.py']
    assert check_perf.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'check could not run: ' in captured.err
    assert 'nowhere.py' in captured.err
    assert works == []


def test_main_with_an_unreadable_require_file_exits_2_before_any_set_up(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    works: list[pathlib.Path] = synthetic(monkeypatch, tmp_path, QUIET)
    argv: list[str] = [*ARGV, '--require-file', str(tmp_path / 'nowhere.json')]
    assert check_perf.main(argv) == 2
    assert 'nowhere.json' in capsys.readouterr().err
    assert works == []


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (RuntimeError('spam went off'), 'RuntimeError: spam went off'),
        (KeyError('eggs'), "KeyError: 'eggs'"),
        (StopIteration(), 'StopIteration'),
    ],
)
def test_main_turns_an_unexpected_error_into_exit_status_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    expected: str,
) -> None:
    # A traceback would end the command with status 1, which a caller
    # reads as a slowdown. A crash of the check is not a verdict.
    works: list[pathlib.Path] = []

    def broken_set_up(
        args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
    ) -> check_perf.Trees:
        works.append(work)
        raise error

    monkeypatch.setattr(check_perf, 'set_up', broken_set_up)
    monkeypatch.chdir(make_checkout(tmp_path))
    assert check_perf.main(ARGV) == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.startswith(f'check could not run: {expected}\n')
    assert 'Traceback (most recent call last)' in captured.err
    assert 'broken_set_up' in captured.err
    assert not works[0].exists()


def test_main_catches_an_unexpected_error_while_reporting(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken_report(
        origin: str,
        builds: dict[str, release_trees.Build],
        findings: list[Finding],
    ) -> None:
        raise RuntimeError('spam went off')

    synthetic(monkeypatch, tmp_path, QUIET)
    monkeypatch.setattr(check_perf, 'report', broken_report)
    assert check_perf.main(ARGV) == 2
    assert 'check could not run: RuntimeError: spam went off\n' in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize('stop', [KeyboardInterrupt(), SystemExit(3)])
def test_main_leaves_an_interrupt_and_an_exit_alone(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: BaseException,
) -> None:
    def stopped(
        args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
    ) -> check_perf.Trees:
        raise stop

    monkeypatch.setattr(check_perf, 'set_up', stopped)
    monkeypatch.chdir(make_checkout(tmp_path))
    with pytest.raises(type(stop)):
        check_perf.main(ARGV)


def test_rounds_help_warns_against_fewer_than_three(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        check_perf.parse_args(['--help'])
    printed: str = ' '.join(capsys.readouterr().out.split())
    assert 'more than half' in printed
    assert 'Fewer than three is not safe at a threshold of five percent' in (
        printed
    )
    # What a slowdown costs in run time is said where the rounds are set.
    assert 'is measured a second time for as many rounds' in printed


@pytest.mark.parametrize(
    'error',
    [
        release_trees.SetupError(
            'no tag v4.1.0 to build the old release from'
        ),
        subprocess.TimeoutExpired(['python'], 3600),
        OSError('no spam left on device'),
    ],
)
def test_main_exits_2_when_the_check_cannot_run(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    def failing_set_up(
        args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
    ) -> check_perf.Trees:
        raise error

    monkeypatch.setattr(check_perf, 'set_up', failing_set_up)
    monkeypatch.chdir(make_checkout(tmp_path))
    assert check_perf.main(ARGV) == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.startswith('check could not run: ')
    # An error the check expects is a reason, not a crash to trace back.
    assert 'Traceback' not in captured.err


def test_main_with_a_child_from_the_wrong_tree_exits_2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The old tree lacks the package and the checkout has it. The workload
    # puts the checkout on sys.path, which a benchmark file often does.
    old: pathlib.Path = tmp_path / 'old'
    old.mkdir()
    new: pathlib.Path = make_tree(tmp_path / 'new', 10)
    checkout: pathlib.Path = use_trees(monkeypatch, tmp_path, old, new)
    make_tree(checkout, 10)
    (checkout / 'benchmarks' / 'workload.py').write_text(
        'import sys\n'
        f'sys.path.append({str(checkout)!r})\n'
        'import spamlib\n'
        "WORKLOAD = {'spamlib.work': spamlib.work}\n"
    )
    assert check_perf.main(ARGV) == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'check could not run: ' in captured.err
    assert f'not from {old.resolve()}' in captured.err


def test_keep_leaves_the_work_directory_and_says_where(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    works: list[pathlib.Path] = synthetic(monkeypatch, tmp_path, QUIET)
    try:
        assert check_perf.main([*ARGV, '--keep']) == 0
        assert works[0].is_dir()
        assert f'work directory kept at {works[0]}' in capsys.readouterr().err
    finally:
        works[0].rmdir()


# The set-up, with the release tooling replaced.


def minor(build: release_trees.Build) -> str:
    """The major.minor version that names the trees of a build."""
    return '.'.join(build.version.split('.')[:2])


def fake_release_tooling(
    monkeypatch: pytest.MonkeyPatch,
    tops: dict[str, list[str]],
    builds: dict[str | None, release_trees.Build] | None = None,
    machine: str = 'arm64',
) -> list[str | None]:
    """Replace everything in release_trees that needs uv or the network.

    The machine is the faked architecture of the machine itself. Per
    ``--python`` value, builds holds what its interpreter answers, which
    is a native default build of that version for a value it does not
    name.
    """
    pythons: list[str | None] = []
    answers: dict[pathlib.Path, release_trees.Build] = {}

    def resolve_release(
        args: argparse.Namespace,
        checkout: pathlib.Path,
        name: str,
        work: pathlib.Path,
    ) -> release_trees.Release:
        assert name == 'spam-utils'
        return release_trees.Release(
            work / 'old.whl', work / 'old-tree', 'PyPI spam-utils==4.1.0'
        )

    def build_new_wheel(
        checkout: pathlib.Path, work: pathlib.Path
    ) -> pathlib.Path:
        return work / 'new.whl'

    def top_level_names(wheel: pathlib.Path) -> list[str]:
        return tops[wheel.name]

    def install_pair(
        checkout: pathlib.Path,
        python: str | None,
        release: release_trees.Release,
        new_wheel: pathlib.Path,
        work: pathlib.Path,
    ) -> release_trees.Pair:
        pythons.append(python)
        build: release_trees.Build = (builds or {}).get(
            python,
            dataclasses.replace(NATIVE, version=f'{python or "3.13"}.1'),
        )
        interpreter: pathlib.Path = (
            work / f'venv-{python or "default"}' / 'bin' / 'python'
        )
        answers[interpreter] = build
        return release_trees.Pair(
            interpreter,
            minor(build),
            work / f'old-{minor(build)}',
            work / f'new-{minor(build)}',
        )

    def interpreter_build(interpreter: pathlib.Path) -> release_trees.Build:
        return answers[interpreter]

    def machine_architecture() -> str:
        return machine

    monkeypatch.setattr(release_trees, 'resolve_release', resolve_release)
    monkeypatch.setattr(release_trees, 'build_new_wheel', build_new_wheel)
    monkeypatch.setattr(release_trees, 'top_level_names', top_level_names)
    monkeypatch.setattr(release_trees, 'install_pair', install_pair)
    monkeypatch.setattr(release_trees, 'interpreter_build', interpreter_build)
    monkeypatch.setattr(
        release_trees, 'machine_architecture', machine_architecture
    )
    return pythons


def make_project(tmp_path: pathlib.Path, pyproject: str) -> pathlib.Path:
    checkout: pathlib.Path = tmp_path / 'project'
    checkout.mkdir()
    (checkout / 'pyproject.toml').write_text(pyproject)
    return checkout


def test_set_up_measures_the_names_both_wheels_install(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pythons: list[str | None] = fake_release_tooling(
        monkeypatch,
        {
            'old.whl': ['spamutils', 'gone'],
            'new.whl': ['shiny', 'spamutils'],
        },
    )
    checkout: pathlib.Path = make_project(
        tmp_path, "[project]\nname = 'spam-utils'\n"
    )
    args: argparse.Namespace = check_perf.parse_args(
        [*ARGV, '--python', '3.10', '--python', '3.14']
    )
    trees: check_perf.Trees = check_perf.set_up(args, checkout, tmp_path)
    assert trees.origin == 'PyPI spam-utils==4.1.0'
    assert trees.names == ['spamutils']
    assert [pair.version for pair in trees.pairs] == ['3.10', '3.14']
    assert pythons == ['3.10', '3.14']


def test_set_up_without_a_python_uses_the_default_interpreter(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pythons: list[str | None] = fake_release_tooling(
        monkeypatch, {'old.whl': ['spamutils'], 'new.whl': ['spamutils']}
    )
    checkout: pathlib.Path = make_project(
        tmp_path, "[project]\nname = 'spam-utils'\n"
    )
    check_perf.set_up(check_perf.parse_args(ARGV), checkout, tmp_path)
    assert pythons == [None]


def test_set_up_without_a_shared_package_is_a_set_up_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_release_tooling(
        monkeypatch, {'old.whl': ['spamutils'], 'new.whl': ['eggutils']}
    )
    checkout: pathlib.Path = make_project(
        tmp_path, "[project]\nname = 'spam-utils'\n"
    )
    with pytest.raises(release_trees.SetupError, match='no top-level'):
        check_perf.set_up(check_perf.parse_args(ARGV), checkout, tmp_path)


@pytest.mark.parametrize('pyproject', ['[tool.spam]\n', 'not = [toml\n'])
def test_set_up_without_a_project_name_is_a_set_up_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    pyproject: str,
) -> None:
    fake_release_tooling(monkeypatch, {})
    checkout: pathlib.Path = make_project(tmp_path, pyproject)
    with pytest.raises(release_trees.SetupError, match=r'pyproject\.toml'):
        check_perf.set_up(check_perf.parse_args(ARGV), checkout, tmp_path)


# The build of an interpreter: named in the report, refused when it is not
# the one the timings are meant for.

NOT_NATIVE: str = (
    f'--python 3.10 resolved to {TRANSLATED.path}, a build for x86_64 on a '
    'machine that is arm64. It does not run natively there, so its timings '
    'say nothing about the code: unchanged code has measured as a slowdown '
    'on a translated build. Look in `uv python list` for '
    'cpython-3.10.22-macos-aarch64, install it with `uv python install '
    '--no-bin cpython-3.10.22-macos-aarch64` when it is missing, and run '
    'again or pass that name to --python'
)
NOT_ASKED: str = (
    f'--python 3.14 resolved to {FREE.path}, a free-threaded build of '
    'Python 3.14.9 that --python did not ask for. A free-threaded build '
    'has timings of its own, which say nothing about the default build '
    'that 3.14 stands for. Look in `uv python list` for '
    'cpython-3.14.9-macos-aarch64, install it with `uv python install '
    '--no-bin cpython-3.14.9-macos-aarch64` when it is missing, and run '
    'again or pass that name to --python. To measure the free-threaded '
    'build, pass --python 3.14t'
)


@pytest.mark.parametrize(
    'asked',
    [None, '3.10', '3.10.22', 'cpython-3.10.22-macos-aarch64-none'],
)
def test_native_default_build_is_accepted(asked: str | None) -> None:
    check_perf.check_build(asked, NATIVE, 'arm64')


def test_build_for_another_architecture_is_refused() -> None:
    with pytest.raises(release_trees.SetupError) as raised:
        check_perf.check_build('3.10', TRANSLATED, 'arm64')
    assert str(raised.value) == NOT_NATIVE


@pytest.mark.parametrize(
    ('asked', 'opening'),
    [
        # Asking for the translated build by its full name does not make
        # its timings mean anything.
        (
            'cpython-3.10.22-macos-x86_64-none',
            '--python cpython-3.10.22-macos-x86_64-none resolved to '
            f'{TRANSLATED.path}, a build for x86_64 on',
        ),
        # Neither does taking whatever the default is.
        (None, f'the default interpreter is {TRANSLATED.path}, a build for'),
    ],
)
def test_build_for_another_architecture_is_refused_however_it_was_asked(
    asked: str | None, opening: str
) -> None:
    with pytest.raises(release_trees.SetupError) as raised:
        check_perf.check_build(asked, TRANSLATED, 'arm64')
    assert str(raised.value).startswith(opening)
    assert str(raised.value).endswith(NOT_NATIVE.split(', a build for')[1])


def test_native_build_is_named_as_uv_names_it_on_the_system() -> None:
    """The advice names a build that `uv python install` knows."""
    emulated: release_trees.Build = dataclasses.replace(
        NATIVE, system='linux', machine='x86_64'
    )
    with pytest.raises(release_trees.SetupError) as raised:
        check_perf.check_build('3.10', emulated, 'aarch64')
    assert '--no-bin cpython-3.10.22-linux-aarch64`' in str(raised.value)


def test_free_threaded_build_for_another_architecture_keeps_its_kind() -> None:
    translated: release_trees.Build = dataclasses.replace(
        FREE, machine='x86_64'
    )
    with pytest.raises(release_trees.SetupError) as raised:
        check_perf.check_build('3.14t', translated, 'arm64')
    assert '--no-bin cpython-3.14.9+freethreaded-macos-aarch64`' in str(
        raised.value
    )


def test_free_threaded_build_nobody_asked_for_is_refused() -> None:
    with pytest.raises(release_trees.SetupError) as raised:
        check_perf.check_build('3.14', FREE, 'arm64')
    assert str(raised.value) == NOT_ASKED


@pytest.mark.parametrize(
    'asked', ['3.14.9', 'cpython-3.14', '>=3.14', 'cpython@3.14']
)
def test_free_threaded_build_is_refused_without_the_t(asked: str) -> None:
    with pytest.raises(release_trees.SetupError, match='did not ask for'):
        check_perf.check_build(asked, FREE, 'arm64')


@pytest.mark.parametrize(
    'asked',
    [
        '3.14t',
        'cpython-3.14t',
        'python3.14t',
        '3.14+freethreaded',
        'cpython-3.14.9+freethreaded-macos-aarch64-none',
        # No --python at all takes the default interpreter as it is.
        None,
    ],
)
def test_free_threaded_build_that_was_asked_for_is_accepted(
    asked: str | None,
) -> None:
    check_perf.check_build(asked, FREE, 'arm64')


@pytest.mark.parametrize(
    ('build', 'line'),
    [
        (
            NATIVE,
            f'perf 3.10: Python 3.10.22, arm64, default build, {NATIVE.path}',
        ),
        (
            FREE,
            'perf 3.14: Python 3.14.9, arm64, free-threaded build, '
            f'{FREE.path}',
        ),
    ],
)
def test_build_line_names_version_machine_kind_and_path(
    build: release_trees.Build, line: str
) -> None:
    assert check_perf.build_line(f'perf {minor(build)}', build) == line


def test_set_up_keeps_the_build_of_every_interpreter(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_release_tooling(
        monkeypatch,
        {'old.whl': ['spamutils'], 'new.whl': ['spamutils']},
        {'3.10': NATIVE, '3.14t': FREE},
    )
    checkout: pathlib.Path = make_project(
        tmp_path, "[project]\nname = 'spam-utils'\n"
    )
    args: argparse.Namespace = check_perf.parse_args(
        [*ARGV, '--python', '3.10', '--python', '3.14t']
    )
    trees: check_perf.Trees = check_perf.set_up(args, checkout, tmp_path)
    assert trees.builds == {'3.10': NATIVE, '3.14': FREE}


def installed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    builds: dict[str | None, release_trees.Build],
) -> list[str]:
    """Let main run its own set-up on faked interpreters of an arm64 machine.

    Returns the versions that were measured, in the order they were.
    """
    measured: list[str] = []
    fake_release_tooling(
        monkeypatch,
        {'old.whl': ['spamutils'], 'new.whl': ['spamutils']},
        builds,
    )
    checkout: pathlib.Path = make_project(
        tmp_path, "[project]\nname = 'spam-utils'\n"
    )
    (checkout / 'benchmarks').mkdir()
    (checkout / 'benchmarks' / 'workload.py').write_text('WORKLOAD = {}\n')

    def fake_measure(
        run: check_perf.Run,
        pair: release_trees.Pair,
        subject: str,
        rounds: int,
    ) -> check_perf.Measured:
        measured.append(pair.version)
        return check_perf.Measured(QUIET, {}, {})

    monkeypatch.setattr(check_perf, 'measure', fake_measure)
    monkeypatch.chdir(checkout)
    return measured


def test_main_names_every_interpreter_before_the_findings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    measured: list[str] = installed(
        monkeypatch, tmp_path, {'3.10': NATIVE, '3.14t': FREE}
    )
    out: pathlib.Path = tmp_path / 'out.json'
    argv: list[str] = [
        *ARGV,
        '--python',
        '3.10',
        '--python',
        '3.14t',
        '--json',
        str(out),
    ]
    assert check_perf.main(argv) == 0
    lines: list[str] = capsys.readouterr().out.splitlines()
    assert lines[:5] == [
        'performance of the working tree against PyPI spam-utils==4.1.0',
        '',
        f'perf 3.10: Python 3.10.22, arm64, default build, {NATIVE.path}',
        f'perf 3.14: Python 3.14.9, arm64, free-threaded build, {FREE.path}',
        '',
    ]
    assert lines[5].startswith('INFO     [perf 3.10] ')
    assert measured == ['3.10', '3.14']
    assert json.loads(out.read_text())['interpreters'] == {
        '3.10': {
            'implementation': 'cpython',
            'version': '3.10.22',
            'system': 'darwin',
            'machine': 'arm64',
            'free_threaded': False,
            'path': str(NATIVE.path),
        },
        '3.14': {
            'implementation': 'cpython',
            'version': '3.14.9',
            'system': 'darwin',
            'machine': 'arm64',
            'free_threaded': True,
            'path': str(FREE.path),
        },
    }


@pytest.mark.parametrize(
    ('pythons', 'builds', 'message'),
    [
        (['3.10'], {'3.10': TRANSLATED}, NOT_NATIVE),
        (['3.14'], {'3.14': FREE}, NOT_ASKED),
        # A wrong second interpreter stops the run before the first one is
        # measured, and not after its rounds.
        (['3.10', '3.14'], {'3.10': NATIVE, '3.14': FREE}, NOT_ASKED),
    ],
)
def test_main_refuses_a_wrong_build_with_exit_status_2(
    pythons: list[str],
    builds: dict[str | None, release_trees.Build],
    message: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    measured: list[str] = installed(monkeypatch, tmp_path, builds)
    argv: list[str] = [
        *ARGV,
        *(arg for python in pythons for arg in ('--python', python)),
    ]
    assert check_perf.main(argv) == 2
    printed: str
    refused: str
    printed, refused = capsys.readouterr()
    assert refused == f'check could not run: {message}\n'
    # No report at all: a caller must not read findings of a wrong build.
    assert printed == ''
    assert measured == []


def test_main_takes_the_default_interpreter_as_it_is_and_names_it(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    measured: list[str] = installed(monkeypatch, tmp_path, {None: FREE})
    assert check_perf.main(ARGV) == 0
    assert capsys.readouterr().out.splitlines()[2] == (
        f'perf 3.14: Python 3.14.9, arm64, free-threaded build, {FREE.path}'
    )
    assert measured == ['3.14']


def test_main_refuses_a_default_interpreter_that_is_not_native(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    measured: list[str] = installed(monkeypatch, tmp_path, {None: TRANSLATED})
    assert check_perf.main(ARGV) == 2
    assert capsys.readouterr().err.startswith(
        f'check could not run: the default interpreter is {TRANSLATED.path}'
    )
    assert measured == []
