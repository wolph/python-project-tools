"""Tests for ``ppt community-files`` and the templates it writes."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import subprocess
from collections.abc import Callable
from typing import Any

import pytest
import yaml

from python_project_tools import (
    cli,
    common,
    community_files as cf,
)

PROJECT: cf.Project = cf.Project('spam-eggs', 'wolph/spam', 'develop')
TEMPLATES: list[str] = sorted(
    {
        *cf.FILES.values(),
        *(name for blocks in cf.BLOCKS.values() for name in blocks.values()),
    }
)


@pytest.fixture(autouse=True)
def repositories(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Stands in for GitHub: the name in the remote and the current name."""
    names: dict[str, str] = {
        'wolph/spam': 'wolph/spam',
        'WoLpH/old-spam': 'wolph/spam',
    }

    def gh_json(args: list[str]) -> object | None:
        assert args[0] == 'api'
        name: str | None = names.get(args[1].removeprefix('repos/'))
        return None if name is None else {'full_name': name}

    monkeypatch.setattr(common, 'gh_json', gh_json)
    return names


def block(name: str, comment: str = '<!-- {} -->', indent: str = '') -> str:
    begin: str = comment.format(f'ppt-begin: {name}')
    end: str = comment.format(f'ppt-end: {name}')
    return f'{indent}{begin}\nold\n{indent}{end}\n'


@pytest.fixture
def checkout(tmp_path: pathlib.Path) -> pathlib.Path:
    """A checkout with the markers in place and outdated blocks."""
    root: pathlib.Path = tmp_path / 'spam'
    workflows: pathlib.Path = root / '.github' / 'workflows'
    workflows.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    remote: str = 'git@github.com:wolph/spam.git'
    subprocess.run(
        ['git', 'remote', 'add', 'origin', remote], cwd=root, check=True
    )
    (root / 'pyproject.toml').write_text("[project]\nname = 'spam-eggs'\n")
    (root / 'CONTRIBUTING.md').write_text(
        '# Contributing\n\nOwn intro.\n\n'
        + block('reporting')
        + '\nMention the eggs.\n\n## Setting up\n\n## Running the tests\n\n'
        + '```bash\n## AI use\n```\n\n'
        + '## Own section\n\n'
        + block('formatting')
        + block('ai-use')
        + block('pull-requests')
    )
    (root / 'SECURITY.md').write_text('# Security\n\n' + block('ai-reports'))
    (root / 'AGENTS.md').write_text(
        block('agents') + '\n## Gotchas\n\nThe eggs are fragile.\n'
    )
    (workflows / 'stale.yml').write_text(
        'on: workflow_dispatch\njobs:\n  stale:\n    runs-on: spam\n'
        + block('needs-author-reply', '# {}', '  ')
    )
    return root


def snapshot(root: pathlib.Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob('*')
        if path.is_file() and '.git' not in path.relative_to(root).parts
    }


def test_check_reports_and_changes_nothing(
    checkout: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before: dict[str, bytes] = snapshot(checkout)
    assert cli.main(['community-files', str(checkout)]) == 1
    assert snapshot(checkout) == before
    out: str = capsys.readouterr().out
    assert 'FAIL AI_POLICY.md: missing' in out
    assert 'FAIL CONTRIBUTING.md [ai-use]: differs' in out


def test_write_then_check_passes(
    checkout: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    assert (
        'EDIT AI_POLICY.md: written, was: missing' in capsys.readouterr().out
    )
    after: dict[str, bytes] = snapshot(checkout)
    assert cli.main(['community-files', str(checkout)]) == 0
    assert 'FAIL' not in capsys.readouterr().out
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    assert snapshot(checkout) == after


def test_write_keeps_the_text_around_the_blocks(
    checkout: pathlib.Path,
) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    text: str = (checkout / 'CONTRIBUTING.md').read_text()
    assert text.startswith('# Contributing\n\nOwn intro.\n')
    assert '\nMention the eggs.\n' in text
    assert '## Own section\n' in text
    assert '\nold\n' not in text
    assert 'https://github.com/wolph/spam/issues' in text
    stale: dict[Any, Any] = yaml.safe_load(
        (checkout / '.github/workflows/stale.yml').read_text()
    )
    assert list(stale['jobs']) == ['stale', 'needs-author-reply']


def test_agent_instructions_keep_the_own_part(
    checkout: pathlib.Path,
) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    text: str = (checkout / 'AGENTS.md').read_text()
    assert text.startswith(
        '<!-- ppt-begin: agents -->\n# Agent instructions\n'
    )
    assert text.endswith(
        '<!-- ppt-end: agents -->\n\n## Gotchas\n\nThe eggs are fragile.\n'
    )
    assert 'an AI agent working on spam-eggs.' in text
    assert 'Branch from `develop`' in text


def test_claude_md_imports_the_agent_instructions(
    checkout: pathlib.Path,
) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    lines: list[str] = (checkout / 'CLAUDE.md').read_text().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith('# ')
    assert lines[1] == '@AGENTS.md'


@pytest.mark.parametrize(
    'heading', ['Setting up', 'Running the tests', 'Automatic formatting']
)
def test_agent_instructions_name_real_sections(heading: str) -> None:
    assert heading in cf.HEADINGS
    assert f'"{heading}"' in PROJECT.render('agent-instructions.md')


@pytest.mark.parametrize('target', ['AI_POLICY.md', 'CONTRIBUTING.md'])
def test_agent_instructions_link_to_shared_files(target: str) -> None:
    assert target in {*cf.FILES, *cf.BLOCKS}
    assert f'[{target}]({target})' in PROJECT.render('agent-instructions.md')


def test_agent_instructions_fit_a_long_package_name() -> None:
    """A Markdown linter in a package counts the rendered line."""
    project: cf.Project = cf.Project('spam' * 8, 'wolph/spam', 'develop')
    lines: list[str] = project.render('agent-instructions.md').splitlines()
    assert max(len(line) for line in lines) <= 79


def test_one_changed_word_is_a_difference(checkout: pathlib.Path) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    policy: pathlib.Path = checkout / 'AI_POLICY.md'
    policy.write_text(policy.read_text().replace('welcome', 'allowed', 1))
    assert cli.main(['community-files', str(checkout)]) == 1


def test_missing_markers_are_reported_and_not_added(
    checkout: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    security: pathlib.Path = checkout / 'SECURITY.md'
    security.write_text('# Security\n')
    assert cli.main(['community-files', '--write', str(checkout)]) == 1
    assert security.read_text() == '# Security\n'
    assert 'ppt-begin: ai-reports' in capsys.readouterr().out


def test_missing_contributing_is_reported(
    checkout: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (checkout / 'CONTRIBUTING.md').unlink()
    assert cli.main(['community-files', '--write', str(checkout)]) == 1
    assert not (checkout / 'CONTRIBUTING.md').exists()
    assert 'CONTRIBUTING.md [ai-use]: no such file' in capsys.readouterr().out


def test_sections_out_of_order_are_reported(checkout: pathlib.Path) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    path: pathlib.Path = checkout / 'CONTRIBUTING.md'
    path.write_text(
        path.read_text().replace('## Setting up\n', '').rstrip()
        + '\n\n## Setting up\n'
    )
    assert cli.main(['community-files', str(checkout)]) == 1


def test_old_issue_template_is_reported(
    checkout: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(['community-files', '--write', str(checkout)]) == 0
    (checkout / '.github' / 'ISSUE_TEMPLATE.md').write_text('spam\n')
    assert cli.main(['community-files', str(checkout)]) == 1
    assert 'FAIL .github/ISSUE_TEMPLATE.md' in capsys.readouterr().out


@pytest.mark.parametrize(
    'text',
    [
        '<!-- ppt-begin: spam -->\n',
        '<!-- ppt-end: spam -->\n',
        '<!-- ppt-end: spam -->\n<!-- ppt-begin: spam -->\n',
        '# ppt-begin: spam\n# ppt-begin: spam\n# ppt-end: spam\n',
    ],
)
def test_broken_markers_raise(text: str) -> None:
    with pytest.raises(cf.CommunityError):
        cf.replace_block(text, 'spam', 'eggs\n')


@pytest.mark.parametrize(
    'remote',
    [
        'git@github.com:wolph/spam.git',
        'https://github.com/wolph/spam',
        'https://github.com/wolph/spam.git',
        'git@github.com:WoLpH/old-spam.git',
    ],
)
def test_read_project(checkout: pathlib.Path, remote: str) -> None:
    subprocess.run(
        ['git', 'remote', 'set-url', 'origin', remote],
        cwd=checkout,
        check=True,
    )
    assert cf.read_project(checkout, 'develop') == PROJECT


def test_unreadable_repository_exits_2(
    checkout: pathlib.Path,
    repositories: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repositories.clear()
    assert cli.main(['community-files', '--write', str(checkout)]) == 2
    assert 'gh cannot read wolph/spam' in capsys.readouterr().err
    assert not (checkout / 'AI_POLICY.md').exists()


def test_other_errors_exit_2(
    checkout: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(
        ['git', 'remote', 'set-url', 'origin', 'https://example.invalid/a/b'],
        cwd=checkout,
        check=True,
    )
    assert cli.main(['community-files', str(checkout)]) == 2
    assert 'not a GitHub repository' in capsys.readouterr().err
    (checkout / 'pyproject.toml').unlink()
    assert cli.main(['community-files', str(checkout)]) == 2
    assert 'no package name' in capsys.readouterr().err


@pytest.mark.parametrize('template', TEMPLATES)
def test_templates_render_clean(template: str) -> None:
    text: str = PROJECT.render(template)
    assert re.search(r'@[A-Z]+@', text) is None
    assert text.isascii()
    assert ';' not in text
    assert text.endswith('\n')
    assert not text.endswith('\n\n')


def test_every_template_file_is_used() -> None:
    folder: pathlib.Path = pathlib.Path(cf.__file__).parent / cf.TEMPLATES
    assert sorted(path.name for path in folder.iterdir()) == TEMPLATES


def test_no_template_is_loaded_as_instructions() -> None:
    """Agents read these names in any directory, and macOS ignores case."""
    loaded: set[str] = {'agents.md', 'claude.md', 'gemini.md'}
    assert not loaded & {name.lower() for name in TEMPLATES}


@pytest.mark.parametrize('form', ['bug_report.yml', 'feature_request.yml'])
def test_forms_ask_for_ai_use(form: str) -> None:
    doc: dict[str, Any] = yaml.safe_load(PROJECT.render(form))
    fields: dict[str, dict[str, Any]] = {f['id']: f for f in doc['body']}
    assert fields['ai-use']['validations'] == {'required': True}
    # A label that doesn't exist in the repository is dropped by GitHub.
    assert 'labels' not in doc


# --- the needs-author-reply job ---------------------------------------------

Event = dict[str, Any]
NOW: dt.datetime = dt.datetime(2027, 1, 31, tzinfo=dt.timezone.utc)


def job() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(
        PROJECT.render('needs-author-reply.yml')
    )
    found: dict[str, Any] = doc['needs-author-reply']
    return found


def script() -> dict[str, Any]:
    """The names the Python script in the job defines."""
    run: str = job()['steps'][0]['run']
    found: re.Match[str] | None = re.search(
        r"<<'PYEOF'\n(.*)PYEOF\n", run, re.DOTALL
    )
    assert found is not None
    names: dict[str, Any] = {'__name__': 'needs_author_reply'}
    exec(compile(found.group(1), 'needs-author-reply', 'exec'), names)
    return names


def labeled(day: int, name: str = 'needs-author-reply') -> Event:
    return {
        'event': 'labeled',
        'created_at': f'2027-01-{day:02}T00:00:00Z',
        'label': {'name': name},
    }


def commented(day: int, login: str) -> Event:
    return {
        'event': 'commented',
        'created_at': f'2027-01-{day:02}T00:00:00Z',
        'user': {'login': login},
    }


def reviewed(day: int, login: str) -> Event:
    return {
        'event': 'reviewed',
        'submitted_at': f'2027-01-{day:02}T00:00:00Z',
        'user': {'login': login},
    }


def forced(day: int, login: str) -> Event:
    return {
        'event': 'head_ref_force_pushed',
        'created_at': f'2027-01-{day:02}T00:00:00Z',
        'actor': {'login': login},
    }


def edited(day: int, login: str) -> Event:
    return {**forced(day, login), 'event': 'edited'}


def committed(day: int, name: str) -> Event:
    return {
        'event': 'committed',
        'author': {'name': name},
        'committer': {'date': f'2027-01-{day:02}T00:00:00Z'},
    }


@pytest.mark.parametrize(
    ('timeline', 'expected'),
    [
        ([labeled(20)], 'waiting'),
        ([labeled(17)], 'expired'),
        ([labeled(18)], 'waiting'),
        ([labeled(1), commented(2, 'eggs')], 'answered'),
        ([labeled(1), reviewed(2, 'eggs')], 'answered'),
        ([labeled(1), forced(2, 'eggs')], 'answered'),
        ([labeled(1), committed(2, 'Eggs')], 'answered'),
        ([labeled(1), edited(2, 'eggs')], 'answered'),
        ([edited(1, 'eggs'), labeled(2)], 'expired'),
        ([labeled(1), edited(2, 'wolph')], 'expired'),
        ([commented(1, 'eggs'), labeled(2)], 'expired'),
        ([labeled(1), commented(2, 'wolph')], 'expired'),
        ([labeled(1), forced(2, 'wolph')], 'expired'),
        ([labeled(1), committed(2, 'autofix-ci[bot]')], 'expired'),
        ([labeled(1), commented(2, 'eggs'), labeled(3)], 'expired'),
        ([labeled(1), labeled(25)], 'waiting'),
        ([labeled(1), labeled(25, 'spam')], 'expired'),
        ([labeled(1), {'event': 'commented', 'user': None}], 'expired'),
    ],
)
def test_decide(timeline: list[Event], expected: str) -> None:
    decide: Callable[..., str] = script()['decide']
    assert decide(timeline, 'eggs', NOW) == expected


def test_job_closes_and_removes_the_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names: dict[str, Any] = script()
    base: str = 'repos/wolph/spam/issues'
    monkeypatch.setenv('GH_REPO', 'wolph/spam')
    user: dict[str, str] = {'login': 'eggs'}
    old: str = '2020-01-01T00:00:00Z'
    asked: Event = {**labeled(1), 'created_at': old}
    soon: str = dt.datetime.now(dt.timezone.utc).isoformat()
    answers: dict[str, list[Event]] = {
        f'{base}?state=open&labels=needs-author-reply&per_page=100': [
            {'number': 1, 'user': user, 'pull_request': {}},
            {'number': 2, 'user': user, 'pull_request': {}},
            {'number': 3, 'user': user, 'pull_request': {}},
            {'number': 4, 'user': user},
            {'number': 5, 'user': user, 'pull_request': {}},
        ],
        f'{base}/1/timeline?per_page=100': [asked],
        f'{base}/2/timeline?per_page=100': [asked, commented(2, 'eggs')],
        f'{base}/3/timeline?per_page=100': [{**asked, 'created_at': soon}],
        f'{base}/5/timeline?per_page=100': [asked],
    }
    calls: list[tuple[str, ...]] = []

    def gh(*args: str) -> str:
        if args[:2] == ('api', 'graphql'):
            changed: bool = args[-1] == 'number=5'
            pull: dict[str, Any] = {
                'lastEditedAt': soon if changed else None,
                'editor': user if changed else None,
            }
            return json.dumps({'data': {'repository': {'pullRequest': pull}}})
        calls.append(args)
        return ''

    names['gh'] = gh
    names['pages'] = answers.__getitem__
    names['main']()
    label: str = 'labels/needs-author-reply'
    assert calls == [
        ('pr', 'close', '1', '--comment', names['MESSAGE']),
        ('api', '-X', 'DELETE', f'{base}/1/{label}'),
        ('api', '-X', 'DELETE', f'{base}/2/{label}'),
        ('api', '-X', 'DELETE', f'{base}/5/{label}'),
    ]


def test_job_permissions() -> None:
    assert job()['permissions'] == {
        'issues': 'write',
        'pull-requests': 'write',
    }
    assert 'uses' not in job()['steps'][0]
