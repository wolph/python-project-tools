"""Check that the working tree is not slower than the last release.

A workload file from the package's own repository is run against the old
release and against the new code, on every Python asked for. A slowdown is
a loss of more than five percent in time, peak memory or import time that
shows up in more than half of the rounds, which is two of the default
three. Within a round the two trees take turns, and the
tree that goes first changes from round to round, so that a busy moment of
the machine or the place in the queue does not land on one side only.

A metric that looks slow is measured a second time, for the same number of
rounds and for its own case alone, and the slowdown counts only when the
second measurement shows it in more than half of its rounds as well. On a
machine that is busy with other work, unchanged code now and then loses
five percent in two rounds out of three. It rarely does so twice in a row.
The second measurement starts with the tree that went second in the first,
so over the two each tree goes first as often.

Run from the checkout::

    ppt check-perf --against 4.1.0 --workload benchmarks/workload.py
        [--from auto|pypi|tag] [--tag v4.1.0] [--python 3.10 --python 3.14]
        [--require NAME ...] [--require-file reach.json]
        [--threshold 5] [--rounds 3] [--fail-on-skip] [--fail-on-warn]
        [--json out.json] [--keep]

The workload file defines ``WORKLOAD``, a dict that maps a dotted public
name, optionally followed by a label as in ``spam.eggs [label]``, to a
callable without arguments. ``--require`` names what must have a case that
was measured, on every Python.

A case that raises on the old release and runs on the new code is an
addition only when its name is proven absent from the old release. A case
the old release has and could not run is skipped, because it was compared
with nothing.

A slowdown that was taken on purpose goes into the workload file as
``ACCEPTED``, a dict that maps a key of ``WORKLOAD`` to a pair of the
release the loss was accepted against and the reason. A slower import is
accepted under the subject the report prints for it, such as
``import spamutils``, because the import runs no case. In a run against
that release the slowdown is reported as accepted and does not fail the
check. Against any other release the entry does nothing, so an acceptance
ends with the next release without anyone removing it.

Every interpreter is asked which build it is, and the report names it
before the findings. A build for another architecture than the machine's
own runs translated, and unchanged code has measured as a slowdown on one.
A free-threaded build has timings of its own. The first always stops the
check, and the second does when ``--python`` did not ask for it with a
``t``, as in ``--python 3.14t``.

Exit status 1 means a slowdown, a break or a required name without a
measured case, with ``--fail-on-skip`` also a case that was skipped, and
with ``--fail-on-warn`` also a warning. Status 2 means the check could not
run, which includes an interpreter of the wrong build.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
import typing
from collections.abc import Callable, Iterable

from python_project_tools import perf_runner, release_trees
from python_project_tools.compat_rules import Finding
from python_project_tools.release_trees import Build, Pair, SetupError

# A peak that grows by less than this many bytes is never a slowdown. A
# small case peaks at a few hundred bytes, where one more cached object or
# a longer string is a large percentage and costs nobody anything.
MEMORY_FLOOR: int = 1024
# Import samples per side and round, of which the minimum is kept. A single
# sample of an unchanged package has been seen 7.5 percent off, and the
# minimum of ten stayed within 2 percent, so never go below ten.
IMPORT_SAMPLES: int = 10
# Children per side and round. A time child that lands on a slow core
# reads several percent high for all of its cases, so each side gets two
# and the best figure per case is kept. Memory is the same in every child.
TIME_CHILDREN: int = 2
CHILDREN: dict[str, int] = {'time': TIME_CHILDREN, 'memory': 1}
# One child times every case of the workload, and a case of a few seconds
# per call is timed for a minute. An hour is a child that hangs.
CHILD_TIMEOUT: int = 3600
ORDER: tuple[str, ...] = (
    'break',
    'slow',
    'missing',
    'skip',
    'accepted',
    'add',
    'info',
)
# The severity column of the report is as wide as the longest name.
WIDTH: int = max(len(name) for name in ORDER)
# An accepted slowdown is in neither this set nor the two that the
# --fail-on options add, so nothing makes it fail the check.
FAILING: frozenset[str] = frozenset({'break', 'slow', 'missing'})
# The outcomes that measured a case on the new code. A skip measured
# nothing, so it never covers a required name.
MEASURED: frozenset[str] = frozenset(
    {'info', 'slow', 'accepted', 'break', 'add'}
)
ABSENT: str = 'LookupError: the workload defines no such case on this side'

# A figure, or the error that was raised in place of it.
Value: typing.TypeAlias = float | str


@dataclasses.dataclass(frozen=True)
class Round:
    """One metric of one case in one round, on both sides."""

    old: Value
    new: Value


# Per case, per metric (time, memory or import), one entry per round.
Samples: typing.TypeAlias = dict[str, dict[str, list[Round]]]

# Whether the dotted name of a case exists in a tree: True, False, or the
# reason it could not be told. Only False proves that a name is absent.
Presence: typing.TypeAlias = bool | str
UNREPORTED: str = 'no run on that side had the case'
DISAGREE: str = 'the runs disagree on whether it exists'


@dataclasses.dataclass(frozen=True)
class Existence:
    """Whether the name of one case exists, on both sides."""

    old: Presence
    new: Presence


Names: typing.TypeAlias = dict[str, Existence]


@dataclasses.dataclass(frozen=True)
class Acceptance:
    """A slowdown that was taken on purpose: against what, and why."""

    release: str
    reason: str


# Per workload key, or for the import under its subject, what the workload
# file lists under ACCEPTED.
Accepted: typing.TypeAlias = dict[str, Acceptance]


@dataclasses.dataclass(frozen=True)
class Measured:
    """What the rounds of one interpreter gave.

    The confirmation holds the second measurement, per case and metric that
    looked slow in the samples. It is empty when nothing did, and in the
    result of a single measurement.
    """

    samples: Samples
    names: Names
    accepted: Accepted
    confirmation: Samples = dataclasses.field(default_factory=dict)


Run: typing.TypeAlias = Callable[[pathlib.Path, str], dict[str, object]]
# Gives the run that measures the named cases and no other. Given no name
# it gives the run for the import of the package, which runs no case.
Narrow: typing.TypeAlias = Callable[[Iterable[str]], Run]
# Where an error was raised, when it was not in the first measurement.
SECOND: str = ' of the second measurement'


def format_seconds(seconds: float) -> str:
    """A duration in the unit that keeps it readable."""
    for unit, size in (('s', 1.0), ('ms', 1e-3), ('us', 1e-6)):
        if seconds >= size:
            return f'{seconds / size:.1f} {unit}'
    return f'{seconds / 1e-9:.1f} ns'


def format_bytes(size: float) -> str:
    """A number of bytes in the unit that keeps it readable."""
    if size < 1024:
        return f'{size:.0f} B'
    for unit in ('KiB', 'MiB'):
        size /= 1024
        if size < 1024:
            return f'{size:.1f} {unit}'
    return f'{size / 1024:.1f} GiB'


# How a metric is named in a message and how its figures are written. The
# import metric is a time, and its subject already says what was imported.
LABELS: dict[str, str] = {'time': 'time', 'memory': 'memory', 'import': 'time'}
FORMATS: dict[str, Callable[[float], str]] = {
    'time': format_seconds,
    'memory': format_bytes,
    'import': format_seconds,
}


def figures(values: Iterable[Value]) -> list[float]:
    """The values that are measurements."""
    return [value for value in values if not isinstance(value, str)]


def errors(values: Iterable[Value]) -> list[str]:
    """The distinct errors among the values, in the order they came."""
    return list(
        dict.fromkeys(value for value in values if isinstance(value, str))
    )


def summary(metrics: dict[str, list[Round]], new: bool) -> str:
    """The best figure of every metric on one side, as in ``time: 1.2 us``."""
    parts: list[str] = []
    for metric, rounds in metrics.items():
        found: list[float] = figures(
            round_.new if new else round_.old for round_ in rounds
        )
        if found:
            parts.append(f'{LABELS[metric]}: {FORMATS[metric](min(found))}')
    return ', '.join(parts)


def spots(label: str, numbers: list[int], total: int) -> str:
    """Where in the rounds of one metric an error was raised."""
    if len(numbers) == total and total > 1:
        return f'{label} in all {total} rounds'
    plural: str = 's' if len(numbers) > 1 else ''
    listed: str = ', '.join(str(number) for number in numbers)
    return f'{label} in round{plural} {listed} of {total}'


def raised(
    metrics: dict[str, list[Round]],
    again: dict[str, list[Round]],
    new: bool,
) -> dict[str, list[str]]:
    """Per distinct error of one side, the metrics and rounds that raised it.

    One error anywhere discards every figure of the case, in the first
    measurement or in the second, so the reader is told how much of the
    case went wrong and in which of the two.
    """
    places: dict[str, list[str]] = {}
    for measured, where in ((metrics, ''), (again, SECOND)):
        for metric, rounds in measured.items():
            numbers: dict[str, list[int]] = {}
            for number, round_ in enumerate(rounds, start=1):
                value: Value = round_.new if new else round_.old
                if isinstance(value, str):
                    numbers.setdefault(value, []).append(number)
            for error, hits in numbers.items():
                places.setdefault(error, []).append(
                    spots(LABELS[metric], hits, len(rounds)) + where
                )
    return places


def located(places: dict[str, list[str]]) -> str:
    """Every error with its places, as in ``E (time in round 2 of 3)``."""
    return ' | '.join(
        f'{error} ({", ".join(where)})' for error, where in places.items()
    )


def unproven(case: str, existence: Existence | None) -> str:
    """What is known of the name of a case the old release could not run.

    Empty when the old release has the name, which is the plain reading of
    "could not run", and when nothing was looked up, as for the import.
    """
    if existence is None or existence.old is True:
        return ''
    name: str = case.split(' [')[0]
    if isinstance(existence.old, str):
        return (
            f', and whether {name} exists there could not be told: '
            f'{existence.old}'
        )
    if existence.new is False:
        return f', and {name} is not in the new code either'
    return (
        f', and whether {name} exists in the new code could not be told: '
        f'{existence.new}'
    )


def old_only_finding(
    label: str,
    case: str,
    metrics: dict[str, list[Round]],
    old_text: str,
    existence: Existence | None,
) -> Finding:
    """The finding for a case that raised on the old release only.

    An addition needs proof: the name is absent from the old release and
    present in the new code. The class of the error proves nothing, because
    a dependency the new wheel dropped raises ModuleNotFoundError in a
    function the old release has had for years.
    """
    proven: bool = (
        existence is not None
        and existence.old is False
        and existence.new is True
    )
    if proven:
        message: str = (
            f'not in the old release, new code: {summary(metrics, new=True)}, '
            f'old release: {old_text}'
        )
        return Finding('add', label, case, message)
    message = (
        f'could not run on the old release: {old_text}'
        f'{unproven(case, existence)}'
    )
    return Finding('skip', label, case, message)


def raising_finding(
    label: str,
    case: str,
    metrics: dict[str, list[Round]],
    existence: Existence | None,
    again: dict[str, list[Round]],
) -> Finding | None:
    """The finding for a case that raised on a side, None when none did.

    A case that raises while it is measured a second time is judged by the
    same rules. Its figures come from the first measurement, which ran.
    """
    old: dict[str, list[str]] = raised(metrics, again, new=False)
    new: dict[str, list[str]] = raised(metrics, again, new=True)
    if not old and not new:
        return None
    if old and new:
        message: str = (
            f'raises on both sides: {located(old)}'
            if old == new
            else f'raises on both sides, old: {located(old)}, '
            f'new: {located(new)}'
        )
        return Finding('skip', label, case, message)
    if new:
        message = (
            f'runs on the old release ({summary(metrics, new=False)}), '
            f'raises on the new code: {located(new)}'
        )
        return Finding('break', label, case, message)
    return old_only_finding(label, case, metrics, located(old), existence)


def ratio(old: float, new: float) -> float:
    """How many times the old figure the new one is."""
    if old == 0:
        # A case that allocates nothing has a peak of zero bytes.
        return math.inf if new > 0 else 1.0
    return new / old


def majority(count: int, total: int) -> bool:
    """True when more than half of the rounds agree. A tie is not enough."""
    return 2 * count > total


@dataclasses.dataclass(frozen=True)
class Loss:
    """What the rounds of one measurement of a metric lost.

    Per round how many times the old figure the new one is, whether that
    is over the threshold, and whether the round shows the loss: over the
    threshold and, for memory, an increase that reaches the floor.
    """

    ratios: list[float]
    over: list[bool]
    shown: list[bool]

    @property
    def slow(self) -> bool:
        """True when more than half of the rounds show the loss.

        One round may fall short, because a real loss of about 7 percent
        on numpy-stl read +3.8%, +7.8%, +8.9% and +12.1%, +7.1%, +5.0%, and
        asking for every round missed it three times out of four.
        Unchanged code never had two rounds over 5 percent there, and one
        round of it reached +4.9%.
        """
        return majority(sum(self.shown), len(self.shown))

    @property
    def percents(self) -> str:
        """The gain or loss of every round, as in ``+5.9%, -1.2%``."""
        return ', '.join(f'{(found - 1) * 100:+.1f}%' for found in self.ratios)


def loss(metric: str, rounds: list[Round], threshold: float) -> Loss:
    """The loss in the rounds of a metric, none of which raised.

    Both measurements of a metric are read by this one rule, so the second
    cannot be stricter or milder than the first.
    """
    pairs: list[tuple[float, float]] = list(
        zip(
            figures(round_.old for round_ in rounds),
            figures(round_.new for round_ in rounds),
            strict=True,
        )
    )
    ratios: list[float] = [ratio(old, new) for old, new in pairs]
    over: list[bool] = [found > 1 + threshold / 100 for found in ratios]
    shown: list[bool] = [
        high and (metric != 'memory' or new - old >= MEMORY_FLOOR)
        for high, (old, new) in zip(over, pairs, strict=True)
    ]
    return Loss(ratios, over, shown)


def second_opinion(
    slow: Finding, metric: str, again: list[Round] | None, threshold: float
) -> Finding:
    """What is left of a slowdown after its second measurement.

    Confirmed, it stays a slowdown and shows both measurements. Not
    confirmed, it is a line of information with both. None says that no
    second measurement was taken at all, and the first then stands alone.
    A second measurement that left this metric out is refused: called slow
    it would fail the check on one measurement, and called not confirmed
    it would pass on a measurement nobody took.
    """
    if again is None:
        return slow
    if not again:
        raise SetupError(
            f'the {LABELS[metric]} of {slow.subject} was slow and was not '
            'measured a second time'
        )
    second: Loss = loss(metric, again, threshold)
    if second.slow:
        return dataclasses.replace(
            slow, message=f'{slow.message}, confirmed ({second.percents})'
        )
    return dataclasses.replace(
        slow,
        severity='info',
        message=f'{slow.message}, not confirmed by a second measurement '
        f'({second.percents})',
    )


def metric_finding(
    label: str,
    case: str,
    metric: str,
    rounds: list[Round],
    threshold: float,
    again: list[Round] | None,
) -> Finding:
    """Slow when both measurements show the loss, info otherwise.

    The figures are the best of each side in the first measurement, and
    the percentages are per round.
    """
    first: Loss = loss(metric, rounds, threshold)
    write: Callable[[float], str] = FORMATS[metric]
    old: float = min(figures(round_.old for round_ in rounds))
    new: float = min(figures(round_.new for round_ in rounds))
    message: str = (
        f'{LABELS[metric]}: {write(old)} -> {write(new)} ({first.percents})'
    )
    if first.slow:
        return second_opinion(
            Finding('slow', label, case, message), metric, again, threshold
        )
    if majority(sum(first.over), len(rounds)):
        message += f', under the floor of {MEMORY_FLOOR} bytes'
    elif any(first.over):
        # Not a slowdown, and the reader should see how close it came.
        message += (
            f', over the threshold in {sum(first.over)} of {len(rounds)} '
            'rounds'
        )
    return Finding('info', label, case, message)


def case_findings(
    label: str,
    case: str,
    metrics: dict[str, list[Round]],
    threshold: float,
    existence: Existence | None,
    again: dict[str, list[Round]] | None,
) -> list[Finding]:
    """One finding for a case that raised, one per metric for one that ran.

    The second measurement of the case holds rounds for its slow metrics.
    None says that no second measurement was taken at all.
    """
    failed: Finding | None = raising_finding(
        label, case, metrics, existence, again or {}
    )
    if failed is not None:
        return [failed]
    return [
        metric_finding(
            label,
            case,
            metric,
            rounds,
            threshold,
            None if again is None else again.get(metric, []),
        )
        for metric, rounds in metrics.items()
        if rounds
    ]


def slow_metrics(
    metrics: dict[str, list[Round]], threshold: float
) -> list[str]:
    """The metrics of one case that its first measurement found slow.

    None for a case that raised. It was compared with nothing, so there is
    no slowdown to measure again.
    """
    if raised(metrics, {}, new=False) or raised(metrics, {}, new=True):
        return []
    return [
        metric
        for metric, rounds in metrics.items()
        if rounds and loss(metric, rounds, threshold).slow
    ]


def suspects(samples: Samples, threshold: float) -> dict[str, list[str]]:
    """Per case the metrics that need a second measurement.

    A pure function of the first measurement, and it reads the rounds by
    the rule the verdict uses. Whether a case is accepted plays no part:
    an accepted slowdown is a slowdown that was confirmed.
    """
    found: dict[str, list[str]] = {
        case: slow_metrics(metrics, threshold)
        for case, metrics in samples.items()
    }
    return {case: metrics for case, metrics in found.items() if metrics}


def same_release(written: str, against: str) -> bool:
    """True when both name one release, each with or without one v."""
    return written.removeprefix('v') == against.removeprefix('v')


def ruled(finding: Finding, entry: Acceptance, against: str) -> Finding:
    """A slowdown of an accepted case: accepted, or back with the reason."""
    if same_release(entry.release, against):
        return dataclasses.replace(
            finding,
            severity='accepted',
            message=f'{finding.message}, accepted against {entry.release}: '
            f'{entry.reason}',
        )
    # The entry is in the file and the case fails all the same, so the
    # reader is told why before they go and look.
    return dataclasses.replace(
        finding,
        message=f'{finding.message}, the acceptance against {entry.release} '
        f'does not apply to {against}',
    )


def unneeded(finding: Finding, entry: Acceptance) -> Finding:
    """The note that an accepted case was measured without a slowdown."""
    # Worded as what this run saw: a loss near the threshold shows in one
    # run and not in the next, and one Python can lose what another keeps.
    return Finding(
        'info',
        finding.source,
        finding.subject,
        'no metric was slow in this run, so the acceptance against '
        f'{entry.release} is no longer needed on this Python',
    )


def weighed(
    found: list[Finding], entry: Acceptance, against: str, doubted: bool
) -> list[Finding]:
    """The findings of one accepted case, with its acceptance applied.

    Only a slowdown is accepted, in every metric that has one. A case that
    raised was compared with nothing, so it stays the break, skip or
    addition it is, and nothing is said about its acceptance. Against
    another release the entry does nothing to a case that is not slow.

    A doubted case had a slow metric in its first measurement. When the
    second did not confirm it, nothing is accepted and nobody is told to
    drop the entry either: one measurement of two saw the loss, which does
    not prove that it is gone.
    """
    if any(finding.severity == 'slow' for finding in found):
        return [
            ruled(finding, entry, against)
            if finding.severity == 'slow'
            else finding
            for finding in found
        ]
    measured: bool = bool(found) and all(
        finding.severity == 'info' for finding in found
    )
    if measured and not doubted and same_release(entry.release, against):
        return [*found, unneeded(found[0], entry)]
    return found


def verdict(
    samples: Samples,
    label: str,
    threshold: float,
    names: Names | None = None,
    accepted: Accepted | None = None,
    against: str = '',
    confirmation: Samples | None = None,
) -> list[Finding]:
    """The findings the samples of one Python give.

    A pure function of its arguments: it starts no process, reads no clock
    and no file, so the same samples always give the same findings.
    Without names nothing is proven absent, so no case is an addition.
    Without accepted entries, or without the release the run is against,
    no slowdown is accepted.

    The confirmation is the second measurement of what ``suspects`` named
    in the samples, and a slowdown counts only when it shows the loss as
    well. Without one the samples are judged alone, which is for a caller
    that has one measurement. The command always passes one, and it is
    empty when nothing looked slow.
    """
    known: Names = names or {}
    taken: Accepted = accepted or {}
    findings: list[Finding] = []
    for case, metrics in samples.items():
        found: list[Finding] = case_findings(
            label,
            case,
            metrics,
            threshold,
            known.get(case),
            None if confirmation is None else confirmation.get(case, {}),
        )
        entry: Acceptance | None = taken.get(case)
        if entry is not None:
            doubted: bool = bool(slow_metrics(metrics, threshold))
            found = weighed(found, entry, against, doubted)
        findings.extend(found)
    return findings


def sort_findings(findings: list[Finding]) -> list[Finding]:
    """The findings with the worst first."""
    rank: dict[str, int] = {name: place for place, name in enumerate(ORDER)}
    return sorted(
        findings,
        key=lambda f: (
            rank.get(f.severity, len(ORDER)),
            f.source,
            f.subject,
            f.message,
        ),
    )


def names_in_file(path: pathlib.Path) -> list[str]:
    """The names in a JSON list, or in the list of a JSON object.

    Of an object the ``require`` list is read, and the ``probe`` list only
    when there is no ``require`` key. A ``require`` list that is empty or
    malformed is never replaced by ``probe``: whoever wrote it decided
    what needs a case.
    """
    try:
        data: object = json.loads(path.read_text())
    except ValueError as error:
        raise SetupError(f'{path} is not JSON: {error}') from error
    names: object = data
    if isinstance(data, dict):
        key: str = 'require' if 'require' in data else 'probe'
        names = data.get(key)
    if not isinstance(names, list) or not all(
        isinstance(name, str) for name in names
    ):
        raise SetupError(
            f'{path} holds neither a list of names nor an object with a '
            '"require" or a "probe" list of names'
        )
    return names


def required_names(names: list[str], file: str | None) -> list[str]:
    """Every name that must have a workload case, each of them once."""
    listed: list[str] = list(names)
    if file is not None:
        listed.extend(names_in_file(pathlib.Path(file)))
    return list(dict.fromkeys(listed))


def missing_findings(
    required: list[str], findings: list[Finding], label: str
) -> list[Finding]:
    """A finding for every required name that one Python did not measure.

    Takes the findings of that Python alone, because a case that ran on
    one interpreter says nothing about another. A name is covered by a key
    that equals it or adds a label, and only when that case was measured.
    """
    missing: list[Finding] = []
    for name in required:
        mine: list[Finding] = [
            finding
            for finding in findings
            if finding.subject == name
            or finding.subject.startswith(f'{name} [')
        ]
        if any(finding.severity in MEASURED for finding in mine):
            continue
        skipped: str = ', '.join(
            dict.fromkeys(finding.subject for finding in mine)
        )
        message: str = (
            f'its cases were not measured (skipped: {skipped})'
            if mine
            else 'no workload case'
        )
        missing.append(Finding('missing', label, name, message))
    return missing


def failure(done: subprocess.CompletedProcess[str]) -> str:
    """How a child ended and the last it said, never ending on a colon."""
    tail: str = ' | '.join((done.stderr or '').strip().splitlines()[-3:])
    said: str = tail or '(no output)'
    if done.returncode >= 0:
        return f'failed with status {done.returncode}: {said}'
    # A negative status is the signal that killed the child. It leaves no
    # message of its own, and "status -9" does not say what happened.
    number: int = -done.returncode
    try:
        name: str = f' ({signal.Signals(number).name})'
    except ValueError:
        name = ''
    return f'was killed by signal {number}{name}: {said}'


@dataclasses.dataclass(frozen=True)
class Probe:
    """What every child process of one interpreter has in common."""

    python: pathlib.Path
    sites: list[pathlib.Path]
    names: list[str]
    workload: pathlib.Path
    # The cases a child measures. Empty for the whole workload.
    cases: tuple[str, ...] = ()

    def only(self, cases: Iterable[str]) -> Run:
        """The run that measures the named cases and no other.

        A slowdown is measured a second time through this, so that a run
        with one slow case does not pay for the whole workload twice.
        """
        return dataclasses.replace(self, cases=tuple(cases)).run

    def run(self, target: pathlib.Path, mode: str) -> dict[str, object]:
        """Run perf_runner.py against one tree and return what it printed.

        A fresh process per call, isolated with -I and -S, with the tree
        as its working directory, so the checkout is not on sys.path.
        """
        cmd: list[str] = [
            str(self.python),
            '-I',
            '-S',
            str(perf_runner.__file__),
            '--path',
            str(target),
            *(arg for site in self.sites for arg in ('--site', str(site))),
            *(arg for name in self.names for arg in ('--package', name)),
            '--workload',
            str(self.workload),
            '--mode',
            mode,
            *(arg for case in self.cases for arg in ('--case', case)),
        ]
        done: subprocess.CompletedProcess[str] = release_trees.run(
            cmd, cwd=target, timeout=CHILD_TIMEOUT
        )
        where: str = f'the {mode} run on {target.name}'
        if done.returncode != 0:
            raise SetupError(f'{where} {failure(done)}')
        try:
            result: object = json.loads(done.stdout)
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise SetupError(
                f'{where} printed no JSON object: {done.stdout[:200]!r}'
            )
        return result


def is_value(value: object) -> typing.TypeGuard[Value]:
    """True for a figure or an error, the two things a runner reports."""
    return isinstance(value, (int, float, str)) and not isinstance(value, bool)


def cases_of(result: dict[str, object], mode: str) -> dict[str, Value]:
    """The figure or error per case that a time or memory run printed."""
    cases: object = result.get('cases')
    if not isinstance(cases, dict) or not all(
        is_value(value) for value in cases.values()
    ):
        raise SetupError(f'the {mode} run printed no usable cases: {cases!r}')
    if not cases:
        # The runner refuses an empty workload. Should a run report none
        # all the same, nothing was timed and the check did not run.
        raise SetupError(
            f'the workload defines no cases, the {mode} run reported none'
        )
    return cases


def is_presence(value: object) -> typing.TypeGuard[Presence]:
    """True for what a runner reports about a name: found, absent or why."""
    return isinstance(value, (bool, str))


def names_of(
    result: dict[str, object], mode: str, cases: dict[str, Value]
) -> dict[str, Presence]:
    """Per case whether its name exists, as a time or memory run printed it.

    A run that does not report every one of its cases is refused: a name
    without a report must never be read as a name that is absent.
    """
    names: object = result.get('names')
    if (
        not isinstance(names, dict)
        or set(names) != set(cases)
        or not all(is_presence(value) for value in names.values())
    ):
        raise SetupError(f'the {mode} run printed no usable names: {names!r}')
    return names


def accepted_of(result: dict[str, object], mode: str) -> Accepted:
    """The ACCEPTED entries that a time or memory run read and printed.

    A run that prints no entries accepted nothing, which fails a slowdown
    and hides none. Entries of another shape are refused.
    """
    entries: object = result.get('accepted', {})
    if not isinstance(entries, dict) or not all(
        perf_runner.is_pair(pair) for pair in entries.values()
    ):
        raise SetupError(
            f'the {mode} run printed no usable accepted entries: {entries!r}'
        )
    return {
        key: Acceptance(release, reason)
        for key, (release, reason) in entries.items()
    }


def united(reports: Iterable[Accepted]) -> Accepted:
    """Every entry the children read, refused when two differ on a case.

    The entries are joined and not compared whole, because a case that
    only one tree defines has its entry on that side only.
    """
    entries: Accepted = {}
    for report in reports:
        for key, entry in report.items():
            if entries.setdefault(key, entry) != entry:
                raise SetupError(
                    f'the runs disagree on ACCEPTED[{key!r}]: '
                    f'{dataclasses.astuple(entries[key])} and '
                    f'{dataclasses.astuple(entry)}'
                )
    return entries


def import_value(result: dict[str, object]) -> Value:
    """The import time or the error that one import run printed."""
    value: object = result.get('import')
    if not is_value(value):
        raise SetupError(f'the import run printed no usable time: {value!r}')
    return value


def best(samples: list[Value]) -> Value:
    """The minimum, or the error when one of the samples is an error."""
    failed: list[str] = errors(samples)
    return failed[0] if failed else min(figures(samples))


def best_cases(children: list[dict[str, Value]]) -> dict[str, Value]:
    """Per case the best figure of the children that ran on one side."""
    keys: dict[str, None] = dict.fromkeys(
        key for cases in children for key in cases
    )
    return {
        key: best([cases.get(key, ABSENT) for cases in children])
        for key in keys
    }


def agreed(reports: Iterable[Presence]) -> Presence:
    """What every report says, or the reason the reports prove nothing.

    A name is absent only when every child of every round said so. One
    child that could not tell, or that found the name, leaves it unproven.
    """
    seen: list[Presence] = list(reports)
    reasons: list[str] = [found for found in seen if isinstance(found, str)]
    if reasons:
        return reasons[0]
    if not seen:
        return UNREPORTED
    return seen[0] if len(set(seen)) == 1 else DISAGREE


def side_names(children: list[dict[str, Presence]]) -> dict[str, Presence]:
    """Per case what the children that ran on one side agree on."""
    keys: dict[str, None] = dict.fromkeys(
        key for names in children for key in names
    )
    return {
        key: agreed(names.get(key, UNREPORTED) for names in children)
        for key in keys
    }


def merged(parts: list[Names]) -> Names:
    """Per case and side what the modes of a round, or the rounds, agree on."""
    keys: dict[str, None] = dict.fromkeys(
        key for part in parts for key in part
    )
    silent: Existence = Existence(UNREPORTED, UNREPORTED)
    return {
        key: Existence(
            agreed(part.get(key, silent).old for part in parts),
            agreed(part.get(key, silent).new for part in parts),
        )
        for key in keys
    }


def side_of(
    results: list[dict[str, object]], mode: str
) -> tuple[dict[str, Value], dict[str, Presence]]:
    """The best figure and the agreed name per case of one side's children."""
    cases: list[dict[str, Value]] = [
        cases_of(result, mode) for result in results
    ]
    names: list[dict[str, Presence]] = [
        names_of(result, mode, found)
        for result, found in zip(results, cases, strict=True)
    ]
    return best_cases(cases), side_names(names)


def take_turns(
    run: Run, mode: str, pair: Pair, new_first: bool, count: int
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Run a mode count times on each tree, one tree after the other.

    Returns what the children printed, for the old tree and for the new
    one. The trees take turns, so a busy moment of the machine does not
    land on one of them only.
    """
    results: dict[str, list[dict[str, object]]] = {'old': [], 'new': []}
    order: list[tuple[str, pathlib.Path]] = [
        ('old', pair.old),
        ('new', pair.new),
    ]
    if new_first:
        order.reverse()
    for _ in range(count):
        for side, target in order:
            results[side].append(run(target, mode))
    return results['old'], results['new']


def cases_round(
    run: Run, mode: str, pair: Pair, new_first: bool
) -> tuple[dict[str, Round], Names, Accepted]:
    """One round of time or memory: per case the best figure of each side.

    Next to the figures, per case whether its name exists on each side. A
    side that does not define a case has reported nothing about its name.
    Last, the accepted slowdowns the children read from the workload.
    """
    old_runs, new_runs = take_turns(run, mode, pair, new_first, CHILDREN[mode])
    old, old_names = side_of(old_runs, mode)
    new, new_names = side_of(new_runs, mode)
    keys: list[str] = list(dict.fromkeys([*old, *new]))
    rounds: dict[str, Round] = {
        key: Round(old.get(key, ABSENT), new.get(key, ABSENT)) for key in keys
    }
    names: Names = {
        key: Existence(
            old_names.get(key, UNREPORTED), new_names.get(key, UNREPORTED)
        )
        for key in keys
    }
    accepted: Accepted = united(
        accepted_of(result, mode) for result in [*old_runs, *new_runs]
    )
    return rounds, names, accepted


def import_round(run: Run, pair: Pair, new_first: bool) -> Round:
    """One round of import time: the best sample of each side."""
    old_runs, new_runs = take_turns(
        run, 'import', pair, new_first, IMPORT_SAMPLES
    )
    return Round(
        best([import_value(result) for result in old_runs]),
        best([import_value(result) for result in new_runs]),
    )


def measure_round(
    run: Run, pair: Pair, subject: str, new_first: bool
) -> tuple[dict[str, dict[str, Round]], Names, Accepted]:
    """One round: time, then memory, then import, the trees taking turns.

    Time and memory never share a process, because tracing allocations
    slows the code down. Returns the figures per case and metric, per case
    what the children of both modes agree on about its name, and the
    accepted slowdowns they read.
    """
    out: dict[str, dict[str, Round]] = {}
    names: list[Names] = []
    accepted: list[Accepted] = []
    for mode in CHILDREN:
        rounds, found, taken = cases_round(run, mode, pair, new_first)
        names.append(found)
        accepted.append(taken)
        for key, round_ in rounds.items():
            out.setdefault(key, {})[mode] = round_
    out[subject] = {'import': import_round(run, pair, new_first)}
    return out, merged(names), united(accepted)


def measure(run: Run, pair: Pair, subject: str, rounds: int) -> Measured:
    """Every round for one interpreter, collected per case and metric."""
    samples: Samples = {}
    names: list[Names] = []
    accepted: list[Accepted] = []
    for number in range(1, rounds + 1):
        print(  # noqa: T201
            f'perf {pair.version}: round {number} of {rounds}',
            file=sys.stderr,
        )
        # The old tree goes first in odd rounds and the new one in even
        # rounds. Whatever going first costs or gains then lands on each
        # side in turn, and not on one side in every round. With an odd
        # number of rounds the old tree still goes first once more often,
        # which the second measurement of a slowdown makes up for.
        measured, found, taken = measure_round(
            run, pair, subject, new_first=number % 2 == 0
        )
        names.append(found)
        accepted.append(taken)
        for case, metrics in measured.items():
            for metric, round_ in metrics.items():
                samples.setdefault(case, {}).setdefault(metric, []).append(
                    round_
                )
    return Measured(samples, merged(names), united(accepted))


def confirm_round(
    narrow: Narrow, pair: Pair, suspects: dict[str, list[str]], new_first: bool
) -> tuple[dict[str, dict[str, Round]], Names, Accepted]:
    """One round of the second measurement: every slow metric, in its mode.

    Time and memory run in the children of a normal round, which measure
    the suspected cases and no other. The import is sampled as in a normal
    round and names no case. A case that a child did not answer for is
    kept as absent on that side, so it can never drop out unseen.
    """
    out: dict[str, dict[str, Round]] = {}
    names: list[Names] = []
    accepted: list[Accepted] = []
    for mode in CHILDREN:
        cases: list[str] = [
            case for case, metrics in suspects.items() if mode in metrics
        ]
        if not cases:
            continue
        rounds, found, taken = cases_round(
            narrow(cases), mode, pair, new_first
        )
        silent: Existence = Existence(UNREPORTED, UNREPORTED)
        names.append({case: found.get(case, silent) for case in cases})
        accepted.append(taken)
        for case in cases:
            out.setdefault(case, {})[mode] = rounds.get(
                case, Round(ABSENT, ABSENT)
            )
    for case, metrics in suspects.items():
        if 'import' in metrics:
            out.setdefault(case, {})['import'] = import_round(
                narrow([]), pair, new_first
            )
    return out, merged(names), united(accepted)


def confirm(
    narrow: Narrow, pair: Pair, rounds: int, suspects: dict[str, list[str]]
) -> Measured:
    """Measure what looked slow a second time, for the same number of rounds.

    Unchanged code read +6.6%, +5.1%, -1.2% on an import while two test
    suites ran next to the check, which is a slowdown by the rule of the
    rounds. Noise of that size rarely shows twice in a row, and a real
    loss does. Only the suspected cases run again, each metric in its own
    mode, so a run without a slowdown starts no extra process.
    """
    samples: Samples = {}
    names: list[Names] = []
    accepted: list[Accepted] = []
    if not suspects:
        return Measured(samples, {}, {})
    plural: str = '' if len(suspects) == 1 else 's'
    for number in range(1, rounds + 1):
        print(  # noqa: T201
            f'perf {pair.version}: second measurement of {len(suspects)} '
            f'case{plural}, round {number} of {rounds}',
            file=sys.stderr,
        )
        # The trees change places per round, and the new tree starts where
        # the old tree started the first measurement. Over the two each
        # tree then goes first as often, whatever the number of rounds, so
        # a cost of going second cannot land on the new tree in both and
        # be confirmed as a slowdown.
        measured, found, taken = confirm_round(
            narrow, pair, suspects, new_first=number % 2 == 1
        )
        names.append(found)
        accepted.append(taken)
        for case, metrics in measured.items():
            for metric, round_ in metrics.items():
                samples.setdefault(case, {}).setdefault(metric, []).append(
                    round_
                )
    return Measured(samples, merged(names), united(accepted))


def twice_seen(first: Names, second: Names) -> Names:
    """The names after both measurements.

    A case that was measured again has more children that looked its name
    up, and a name is absent only when every one of them said so. A case
    that was measured once keeps what the first measurement found.
    """
    again: Names = {
        case: existence for case, existence in second.items() if case in first
    }
    return {
        **first,
        **merged([{case: first[case] for case in again}, again]),
    }


def measure_twice(
    run: Run,
    narrow: Narrow,
    pair: Pair,
    subject: str,
    rounds: int,
    threshold: float,
) -> Measured:
    """Both measurements of one interpreter: every case, then the suspects."""
    first: Measured = measure(run, pair, subject, rounds)
    second: Measured = confirm(
        narrow, pair, rounds, suspects(first.samples, threshold)
    )
    return Measured(
        first.samples,
        twice_seen(first.names, second.names),
        united([first.accepted, second.accepted]),
        second.samples,
    )


# What uv calls a system and an architecture in the name of a build, where
# that is not what an interpreter calls them.
UV_SYSTEMS: dict[str, str] = {'darwin': 'macos', 'win32': 'windows'}
UV_MACHINES: dict[str, str] = {
    'arm64': 'aarch64',
    'ARM64': 'aarch64',
    'AMD64': 'x86_64',
}
# The t behind a version that asks uv for a free-threaded build, as in
# 3.14t, and the way uv spells such a build in the names it lists.
FREE_THREADED: re.Pattern[str] = re.compile(r'\dt\b|\+freethreaded')


def asks_free_threaded(request: str | None) -> bool:
    """True when a ``--python`` value asks for a free-threaded build."""
    return request is not None and FREE_THREADED.search(request) is not None


def minor_version(build: Build) -> str:
    """The major.minor version of a build, which is what a run is named by."""
    return '.'.join(build.version.split('.')[:2])


def uv_name(build: Build, machine: str, free_threaded: bool) -> str:
    """How uv names the build of the same release for a machine.

    Without the C library that ends the full name, which uv does not need
    and which the interpreter was not asked for.
    """
    kind: str = '+freethreaded' if free_threaded else ''
    return (
        f'{build.implementation}-{build.version}{kind}-'
        f'{UV_SYSTEMS.get(build.system, build.system)}-'
        f'{UV_MACHINES.get(machine, machine)}'
    )


def advice(name: str) -> str:
    """What to do about a wrong build, given the name of the right one."""
    return (
        f'Look in `uv python list` for {name}, install it with `uv python '
        f'install --no-bin {name}` when it is missing, and run again or '
        'pass that name to --python'
    )


def check_build(request: str | None, build: Build, native: str) -> None:
    """Refuse a build whose timings are not the ones the run is for.

    uv takes the newest patch release it has for a version. On an arm64
    machine that was once an x86_64 build of 3.10, on which the import
    time of unchanged code was a confirmed slowdown in 2 of 8 runs, and
    for 3.14 it was a free-threaded build. Nobody had asked for either.

    A build for another architecture is refused however it was asked for,
    by its full name and as the default interpreter included, because no
    way of asking makes its timings mean anything. A free-threaded build
    is refused only when a ``--python`` value without the t resolved to
    it: the default interpreter is taken as it is.
    """
    found: str = (
        f'the default interpreter is {build.path}'
        if request is None
        else f'--python {request} resolved to {build.path}'
    )
    wanted: bool = request is None or asks_free_threaded(request)
    if build.machine != native:
        name: str = uv_name(build, native, build.free_threaded and wanted)
        raise SetupError(
            f'{found}, a build for {build.machine} on a machine that is '
            f'{native}. It does not run natively there, so its timings say '
            'nothing about the code: unchanged code has measured as a '
            f'slowdown on a translated build. {advice(name)}'
        )
    if build.free_threaded and not wanted:
        minor: str = minor_version(build)
        raise SetupError(
            f'{found}, a free-threaded build of Python {build.version} that '
            '--python did not ask for. A free-threaded build has timings of '
            'its own, which say nothing about the default build that '
            f'{minor} stands for. {advice(uv_name(build, native, False))}. '
            f'To measure the free-threaded build, pass --python {minor}t'
        )


def build_line(label: str, build: Build) -> str:
    """One line that says which interpreter the findings of a label are of."""
    kind: str = (
        'free-threaded build' if build.free_threaded else 'default build'
    )
    return (
        f'{label}: Python {build.version}, {build.machine}, {kind}, '
        f'{build.path}'
    )


@dataclasses.dataclass
class Trees:
    """Where the old release came from and what was installed to measure.

    The builds are keyed like every result of a run, on the version of
    the pair they belong to.
    """

    origin: str
    names: list[str]
    pairs: list[Pair]
    builds: dict[str, Build]


def set_up(
    args: argparse.Namespace, checkout: pathlib.Path, work: pathlib.Path
) -> Trees:
    """Fetch or build both wheels and install them for every interpreter."""
    release: release_trees.Release = release_trees.resolve_release(
        args, checkout, release_trees.project_name(checkout), work
    )
    new_wheel: pathlib.Path = release_trees.build_new_wheel(checkout, work)
    # Only a package that both wheels install can be compared, and the same
    # names must be imported on both sides for the import time to be fair.
    names: list[str] = sorted(
        set(release_trees.top_level_names(release.wheel))
        & set(release_trees.top_level_names(new_wheel))
    )
    if not names:
        raise SetupError(
            'the old release and the working tree share no top-level package'
        )
    native: str = release_trees.machine_architecture()
    pairs: list[Pair] = []
    builds: dict[str, Build] = {}
    for python in args.python or [None]:
        pair: Pair = release_trees.install_pair(
            checkout, python, release, new_wheel, work
        )
        # Asked of the interpreter of the venv, which is the one that will
        # be timed, and before anything is: a wrong build among several
        # interpreters stops the run without a round of the others.
        build: Build = release_trees.interpreter_build(pair.python)
        check_build(python, build, native)
        pairs.append(pair)
        builds[pair.version] = build
    return Trees(release.origin, names, pairs, builds)


@dataclasses.dataclass
class Result:
    """What the check found, and the numbers it was found in."""

    origin: str
    # Per Python the build of the interpreter that was measured.
    builds: dict[str, Build]
    findings: list[Finding]
    samples: dict[str, Samples]
    names: dict[str, Names]
    accepted: dict[str, Accepted]
    # Per Python the second measurement of what looked slow in the samples.
    confirmation: dict[str, Samples]


def check(
    args: argparse.Namespace,
    checkout: pathlib.Path,
    work: pathlib.Path,
    workload: pathlib.Path,
    required: list[str],
) -> Result:
    """Measure on every interpreter and turn the samples into findings."""
    trees: Trees = set_up(args, checkout, work)
    subject: str = perf_runner.import_key(trees.names)
    measured: dict[str, Measured] = {}
    findings: list[Finding] = []
    for pair in trees.pairs:
        probe: Probe = Probe(
            pair.python,
            release_trees.site_dirs(pair.python),
            trees.names,
            workload,
        )
        label: str = f'perf {pair.version}'
        seen: Measured = measure_twice(
            probe.run, probe.only, pair, subject, args.rounds, args.threshold
        )
        measured[pair.version] = seen
        # An acceptance names the release as --against spells it, never
        # the tag or the place the old release came from.
        found: list[Finding] = verdict(
            seen.samples,
            label,
            args.threshold,
            seen.names,
            seen.accepted,
            args.against,
            seen.confirmation,
        )
        # Required names are judged per interpreter, on its own findings.
        findings.extend([*found, *missing_findings(required, found, label)])
    return Result(
        trees.origin,
        trees.builds,
        sort_findings(findings),
        {version: seen.samples for version, seen in measured.items()},
        {version: seen.names for version, seen in measured.items()},
        {version: seen.accepted for version, seen in measured.items()},
        {version: seen.confirmation for version, seen in measured.items()},
    )


def run_check(args: argparse.Namespace, checkout: pathlib.Path) -> Result:
    """Check what costs nothing first, then run in a work directory."""
    workload: pathlib.Path = (checkout / args.workload).resolve()
    if not workload.is_file():
        raise SetupError(f'no workload file {workload}')
    required: list[str] = required_names(args.require, args.require_file)
    work: pathlib.Path = pathlib.Path(tempfile.mkdtemp(prefix='check-perf-'))
    try:
        return check(args, checkout, work, workload, required)
    finally:
        if args.keep:
            print(  # noqa: T201
                f'work directory kept at {work}: old-X.Y and new-X.Y hold '
                'the two trees',
                file=sys.stderr,
            )
        else:
            shutil.rmtree(work, ignore_errors=True)


def report(
    origin: str, builds: dict[str, Build], findings: list[Finding]
) -> None:
    """Print the interpreters, then the findings, worst first, and count them.

    The interpreters come first because every figure under them is only
    worth what the build it was measured on is.
    """
    print(f'performance of the working tree against {origin}\n')  # noqa: T201
    for version, build in builds.items():
        print(build_line(f'perf {version}', build))  # noqa: T201
    print()  # noqa: T201
    for finding in findings:
        print(  # noqa: T201
            f'{finding.severity.upper():{WIDTH}} [{finding.source}] '
            f'{finding.subject}: {finding.message}'
        )
    counts: dict[str, int] = {
        name: sum(finding.severity == name for finding in findings)
        for name in ORDER
    }
    print(  # noqa: T201
        f'\n{counts["break"]} breaks, {counts["slow"]} slowdowns, '
        f'{counts["missing"]} missing, {counts["skip"]} skipped, '
        f'{counts["accepted"]} accepted, {counts["add"]} additions, '
        f'{counts["info"]} measured without a slowdown'
    )


def samples_json(measured: dict[str, Samples]) -> dict[str, object]:
    """Per Python, case and metric the rounds of one measurement."""
    return {
        version: {
            case: {
                metric: [dataclasses.asdict(round_) for round_ in rounds]
                for metric, rounds in metrics.items()
            }
            for case, metrics in samples.items()
        }
        for version, samples in measured.items()
    }


def as_json(result: Result) -> dict[str, object]:
    """What --json writes: builds, findings, measurements, names, accepted.

    The interpreters are the builds that were measured, per Python as in
    the line the report prints for each. The confirmation has the shape of
    the samples and holds the cases and metrics that were measured a second
    time, which is none on a Python without a slow metric in its samples.
    """
    return {
        'interpreters': {
            version: {**dataclasses.asdict(build), 'path': str(build.path)}
            for version, build in result.builds.items()
        },
        'findings': [
            dataclasses.asdict(finding) for finding in result.findings
        ],
        'samples': samples_json(result.samples),
        'confirmation': samples_json(result.confirmation),
        'names': {
            version: {
                case: dataclasses.asdict(existence)
                for case, existence in names.items()
            }
            for version, names in result.names.items()
        },
        'accepted': {
            version: {
                case: dataclasses.asdict(entry)
                for case, entry in accepted.items()
            }
            for version, accepted in result.accepted.items()
        },
    }


def round_count(text: str) -> int:
    """The --rounds value: a whole number of at least one."""
    count: int = int(text)
    if count < 1:
        raise argparse.ArgumentTypeError('at least one round is needed')
    return count


def percentage(text: str) -> float:
    """The --threshold value: a finite percentage of zero or more."""
    value: float = float(text)
    if not 0 <= value < math.inf:
        raise argparse.ArgumentTypeError(
            'a percentage of zero or more is needed'
        )
    return value


def add_release_options(parser: argparse.ArgumentParser) -> None:
    """The options that mean what they mean in ``ppt check-compat``.

    Of these ``--python`` is stricter here, because this check times the
    interpreter it gets and that one does not.
    """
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
        help='where the old release comes from, default: PyPI when it has '
        'it, else the tag',
    )
    parser.add_argument(
        '--tag',
        help='git tag of the old release, default: v<version> or <version>',
    )
    parser.add_argument(
        '--python',
        action='append',
        help='interpreter version to measure on, repeatable. A build for '
        'another architecture than that of the machine is refused, and so '
        'is a free-threaded build unless the value asks for one, as 3.14t '
        'does',
    )
    parser.add_argument(
        '--json', help='also write the findings and the samples to this file'
    )
    parser.add_argument(
        '--keep',
        action='store_true',
        help='keep the work directory for inspection',
    )


def add_measure_options(parser: argparse.ArgumentParser) -> None:
    """The options that say what is measured and when it is a slowdown."""
    parser.add_argument(
        '--workload',
        required=True,
        help='workload file, relative to the checkout',
    )
    parser.add_argument(
        '--require',
        action='append',
        default=[],
        metavar='NAME',
        help='dotted name that must have a workload case that was '
        'measured, on every Python, repeatable',
    )
    parser.add_argument(
        '--require-file',
        help='JSON file with the required names: a list, or an object '
        'whose "require" list is read, or its "probe" list when it has '
        'no "require" key',
    )
    parser.add_argument(
        '--threshold',
        type=percentage,
        default=5.0,
        help='percentage a metric may lose before it is a slowdown, '
        'default: 5',
    )
    parser.add_argument(
        '--rounds',
        type=round_count,
        default=3,
        # One round is one comparison, and a single round of unchanged
        # code has read +11.7% on a case of 160 ns. With one or two rounds
        # that reading alone decides, or stops a real loss from deciding.
        help='rounds, of which more than half must show the loss, '
        'default: 3. A metric that looks slow is measured a second time '
        'for as many rounds. Fewer than three is not safe at a threshold '
        'of five percent, because one noisy round then decides',
    )


def add_fail_options(parser: argparse.ArgumentParser) -> None:
    """The options that make more findings fail the check."""
    parser.add_argument(
        '--fail-on-skip',
        action='store_true',
        help='exit with status 1 when a case was skipped, because a case '
        'that was not measured is not a pass',
    )
    parser.add_argument(
        '--fail-on-warn',
        action='store_true',
        # Callers pass one set of options to this check and to
        # check-compat, which does give warnings.
        help='exit with status 1 when a finding is a warning. This check '
        'gives none today',
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog='ppt check-perf', description=(__doc__ or '').split('\n\n')[0]
    )
    add_release_options(parser)
    add_measure_options(parser)
    add_fail_options(parser)
    return parser.parse_args(argv)


def exit_status(
    findings: list[Finding], *, fail_on_skip: bool, fail_on_warn: bool
) -> int:
    """Status 1 when a finding fails the check, and 0 when none does."""
    failing: set[str] = set(FAILING)
    if fail_on_skip:
        failing.add('skip')
    if fail_on_warn:
        failing.add('warn')
    return int(any(finding.severity in failing for finding in findings))


def run_and_report(args: argparse.Namespace) -> int:
    """Run the check, report, and return the exit status."""
    try:
        result: Result = run_check(args, pathlib.Path.cwd())
    except (SetupError, subprocess.TimeoutExpired, OSError) as error:
        print(f'check could not run: {error}', file=sys.stderr)  # noqa: T201
        return 2
    report(result.origin, result.builds, result.findings)
    if args.json:
        try:
            pathlib.Path(args.json).write_text(
                json.dumps(as_json(result), indent=1) + '\n'
            )
        except OSError as error:
            # The findings are on stdout by now, but the caller that asked
            # for the file would go on with a missing or an old one.
            print(f'could not write {args.json}: {error}', file=sys.stderr)  # noqa: T201
            return 2
    return exit_status(
        result.findings,
        fail_on_skip=args.fail_on_skip,
        fail_on_warn=args.fail_on_warn,
    )


def main(argv: list[str]) -> int:
    """Run the check and report.

    Exit status 1 on a failing finding, with --fail-on-skip on a skipped
    case as well, and with --fail-on-warn on a warning. Status 2 when the
    check could not run, whatever the reason: an exception that nothing
    expected would otherwise leave as a traceback with status 1, which a
    caller reads as a slowdown.
    """
    args: argparse.Namespace = parse_args(argv)
    try:
        return run_and_report(args)
    except Exception as error:  # noqa: BLE001 - the last line of defence
        reason: str = f'{type(error).__name__}: {error}'.removesuffix(': ')
        print(f'check could not run: {reason}', file=sys.stderr)  # noqa: T201
        traceback.print_exc(file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
