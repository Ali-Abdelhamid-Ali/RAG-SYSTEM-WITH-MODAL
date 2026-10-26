"""Real Git object comparisons: no network or live Press operations."""
import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from tools.press_rollout.code_only_check import canonical, check, tree
from tools.release.export_app_repo import PROVENANCE, parse_provenance, provenance_bytes


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


def commit(repo, *, refresh=True):
    git(repo, 'add', '.')
    if refresh:
        files = {}
        for entry in subprocess.check_output(['git', '-C', str(repo), 'ls-files', '-z']).split(b'\0'):
            if not entry or entry.decode() == PROVENANCE:
                continue
            name = entry.decode()
            path = repo / name
            # Git stores a symlink's target string as its blob.
            raw = str(path.readlink()).encode() if path.is_symlink() else path.read_bytes()
            mode = '0755' if path.stat().st_mode & 0o111 else '0644'
            files[name] = {'path': name, 'mode': mode, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        entries = [files[name] for name in sorted(files)]
        (repo / PROVENANCE).write_bytes(provenance_bytes({'schema': 'raven-app-source/1',
            'monorepo_commit': 'a' * 40, 'source_mode': 'git', 'files': entries,
            'tree_sha256': hashlib.sha256(canonical(entries)).hexdigest()}))
        git(repo, 'add', '.')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'fixture')
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def exported(tmp_path):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'raven_chat_bridge').mkdir()
    (tmp_path / 'raven_chat_bridge/hooks.py').write_text('')
    (tmp_path / 'raven_chat_bridge/api.py').write_text('VALUE = 1\n')
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "raven_chat_bridge"\n')
    return tmp_path, commit(tmp_path)


@pytest.mark.parametrize('name', ['raven_chat_bridge/api.py', 'tests/test_api.py',
                                 'raven_chat_bridge/public/chat.js', 'raven_chat_bridge/templates/card.html'])
def test_regular_code_and_template_changes_pass(exported, name):
    repo, live = exported
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('updated\n')
    assert check(repo, live, commit(repo)) == []


@pytest.mark.parametrize('name', [
    'endpoint_contracts.json', 'module_boundaries.json', 'registry-name.json',
    'package.json', 'contracts/endpoint_contracts.json',
    'contracts/assistant_v2/goldens/example.json', 'contracts/schema.py',
    'README.md', 'raven_chat_bridge/A0_IMPLEMENTATION.md',
    'raven_chat_bridge/config/README.md', 'docs/nested/guide.md',
])
def test_registries_contracts_and_docs_are_code_only(exported, name):
    repo, live = exported
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('updated\n')

    assert check(repo, live, commit(repo)) == []


def test_new_test_fixture_json_is_code_only(exported):
    repo, live = exported
    target = repo / 'tests/fixtures/commission39-disarm.json'
    target.parent.mkdir(parents=True)
    target.write_text('{"synthetic": true}\n')

    assert check(repo, live, commit(repo)) == []


@pytest.mark.parametrize('name', [
    'pyproject.toml', 'setup.py', 'requirements.txt', 'yarn.lock',
    'raven_chat_bridge/hooks.py', 'raven_chat_bridge/patches.txt',
    'raven_chat_bridge/patches/v1.py', 'raven_chat_bridge/doctype/task/task.json',
    'raven_chat_bridge/doctype/task/task.py', 'raven_chat_bridge/fixtures/a.json',
    'raven_chat_bridge/config/desktop.py', 'raven_chat_bridge/install.py',
    'raven_chat_bridge/new.json', 'vendor/sdk.whl', 'deploy/worker.py',
    'SOURCE-REVISION.json', 'raven_chat_bridge/public/chat.css',
    'registry1.json', 'Registry.json', 'other/registry.json', 'contracts/unknown.txt',
])
def test_migration_dependency_schema_config_and_unknown_paths_refused(exported, name):
    repo, live = exported
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('changed\n')
    assert check(repo, live, commit(repo))


@pytest.mark.parametrize('name', [
    'raven_chat_bridge/education/doctype/task/task.json',
    'raven_chat_bridge/fixtures/hooks_fixture.json',
    'raven_chat_bridge/config/settings.json',
    'raven_chat_bridge/workspace/main.json',
    'raven_chat_bridge/report/main.json',
    'raven_chat_bridge/page/main.json',
    'raven_chat_bridge/print_format/main.json',
    'raven_chat_bridge/web_form/main.json',
    'raven_chat_bridge/notification/main.json',
    'raven_chat_bridge/custom/main.json',
    'raven_chat_bridge/dashboard/main.json',
    'raven_chat_bridge/dashboard_chart/main.json',
    'raven_chat_bridge/number_card/main.json',
    'raven_chat_bridge/module_def/main.json',
    'raven_chat_bridge/translations/main.json',
    'raven_chat_bridge/patches/main.json',
    'raven_chat_bridge/hooks.py', 'raven_chat_bridge/patches.txt',
    'contracts/hooks.py', 'contracts/patches.json', 'docs/patches.md',
])
def test_schema_and_hook_fixtures_remain_migration_refusals(exported, name):
    repo, live = exported
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{}\n')

    assert any('migration trigger' in reason for reason in check(repo, live, commit(repo)))


@pytest.mark.parametrize('change', ['delete', 'rename', 'symlink', 'mode'])
def test_destructive_and_nonregular_changes_refused(exported, change):
    repo, live = exported
    target = repo / 'raven_chat_bridge/api.py'
    if change == 'delete':
        target.unlink()
    elif change == 'rename':
        target.rename(target.with_name('renamed.py'))
    elif change == 'symlink':
        target.unlink()
        target.symlink_to('hooks.py')
    else:
        target.chmod(0o755)
    assert check(repo, live, commit(repo))


@pytest.mark.parametrize('tamper', ['missing', 'stale', 'review', 'malformed'])
def test_provenance_is_required_and_bound_to_git_tree(exported, tamper):
    repo, live = exported
    target = repo / PROVENANCE
    if tamper == 'missing':
        target.unlink()
    elif tamper == 'stale':
        (repo / 'raven_chat_bridge/api.py').write_text('not in manifest\n')
    elif tamper == 'review':
        revision = parse_provenance(target.read_bytes(), PROVENANCE)
        revision['source_mode'] = 'worktree-review'
        target.write_bytes(provenance_bytes(revision))
    else:
        target.write_text('[]')
    candidate = commit(repo, refresh=False)
    assert any('candidate:' in reason for reason in check(repo, live, candidate))


def test_noop_passes_and_refs_are_not_accepted(exported):
    repo, live = exported
    assert check(repo, live, live) == []
    assert check(repo, 'HEAD', live)
    assert tree(repo, live)['raven_chat_bridge/api.py'][0] == '100644'


def test_frappe_14_plus_patch_section_header_only_change_is_not_a_patch_migration(exported):
    repo, live = exported
    patches = repo / 'raven_chat_bridge/patches.txt'
    patches.write_text('[post_model_sync]\nexample.patch\n')
    live = commit(repo)
    patches.write_text('[pre_model_sync]\n\n[post_model_sync]\nexample.patch\n')
    candidate = commit(repo)

    assert check(repo, live, candidate) == []


def test_patch_entry_change_remains_a_migration_refusal(exported):
    repo, live = exported
    patches = repo / 'raven_chat_bridge/patches.txt'
    patches.write_text('[pre_model_sync]\n\n[post_model_sync]\nexample.patch\n')
    live = commit(repo)
    patches.write_text('[pre_model_sync]\n\n[post_model_sync]\nexample.changed_patch\n')
    candidate = commit(repo)

    assert any('migration trigger' in reason for reason in check(repo, live, candidate))


def test_cli_returns_failure_for_missing_commit_without_traceback(exported):
    repo, live = exported
    script = Path(__file__).resolve().parents[3] / 'tools/press_rollout/code_only_check.py'
    result = subprocess.run([sys.executable, str(script), live, 'f' * 40, '--repo', str(repo)],
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert 'REFUSED' in result.stdout
    assert not result.stderr


def test_monorepo_is_refused(exported):
    repo, live = exported
    (repo / 'bridge').mkdir()
    (repo / 'bridge/pyproject.toml').write_text('')
    assert any('monorepo' in reason for reason in check(repo, live, commit(repo)))


def test_legacy_live_readable_until_flip_but_transition_needs_regular_deploy(exported, monkeypatch):
    from tools.release.export_app_repo import LEGACY_POLICY_ENV, LEGACY_PROVENANCE

    repo, _live = exported
    revision = parse_provenance((repo / PROVENANCE).read_bytes(), PROVENANCE)
    (repo / PROVENANCE).unlink()
    (repo / LEGACY_PROVENANCE).write_bytes(canonical(revision))
    legacy = commit(repo, refresh=False)
    monkeypatch.setenv(LEGACY_POLICY_ENV, '1')
    assert check(repo, legacy, legacy) == []
    (repo / LEGACY_PROVENANCE).unlink()
    candidate = commit(repo)
    reasons = check(repo, legacy, candidate)
    assert any('deletion' in reason for reason in reasons)
    assert not any(reason.startswith('live:') for reason in reasons)
    monkeypatch.setenv(LEGACY_POLICY_ENV, '0')
    assert any('legacy JSON provenance refused' in reason for reason in check(repo, legacy, candidate))


def test_packaging_file_list_change_requires_regular_deploy(exported):
    repo, live = exported
    (repo / 'MANIFEST.in').write_text('include new-file.txt\n')
    assert any('MANIFEST.in packaging file list changed' in reason for reason in check(repo, live, commit(repo)))


def test_provenance_is_ordinary_python_without_noncode_exception():
    from tools.press_rollout.code_only_check import path_reason

    assert path_reason(PROVENANCE) is None
    assert path_reason('SOURCE-REVISION') is not None
